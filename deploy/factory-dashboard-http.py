#!/usr/bin/env python3
"""Read-only static server for the pushed factory dashboard (pc-wsl-bots).

An example for the pc-wsl-bots WSL node, run by
deploy/factory-dashboard-http.service. Nothing in this repository installs
or starts it. Standard library only, so it runs from a single copied file.

It replaces `python3 -m http.server`, which serves any path under its
directory, follows symlinks out of it, lists directories, and serves the
working directory (for a user unit, the home directory) when --directory is
empty. This server:

- binds only TAILNET_IP, which must be an IPv4 address in Tailscale's
  100.64.0.0/10 range (never a wildcard, loopback or LAN address);
- serves DASHBOARD_DIR, which must be set, absolute, an existing directory,
  and neither / nor $HOME nor any directory that contains $HOME (it is
  resolved through symlinks before those checks);
- answers GET and HEAD for the snapshot, and only for /, /status.json, the
  Mission Control pages (/index.html, the Floor, /inbox.html, /backlog.html,
  /tickets.html, /ticket.html, /report.html, /machine.html, /accounts.html),
  /tickets.json (the ticket records), /inbox.json
  (the Inbox packets) and /evals.json (the weekly eval
  bundle), the files `orch dashboard push` writes. Every other path, including the weekly-*.json reports, dot-files
  such as the push's temp files and anything with `..` or an encoded slash, is
  404, and no directory is ever listed;
- gzips the four JSON files and the static assets for a client that accepts
  it, and never a page. A browser may keep app.css, app.js and auth.js but
  must ask again before each use. Everything else in the snapshot is no-store.
  Those three and status.json carry an ETag, and a request that names the
  current one gets an empty 304;
- answers GET and HEAD for the retired pages (REDIRECTS) with a
  301 to their Mission Control page, before any auth check, with a relative
  Location that keeps the query, so it resolves under a mount prefix too;
- also answers GET and HEAD for a QA run's evidence (qa/<run_id>/ under the
  directory, as qa_evidence.collect() lays out lanes): /qa/runs/<run_id>
  serves that run's index.html, and /qa/runs/<run_id>/lane-<n>/<path>
  serves one file of lane n. The raw path is split on / before each part is
  decoded, and a part that is empty, starts with a dot, or decodes to hold
  /, a backslash or NUL is 404, as is a run id outside [A-Za-z0-9._-]{1,64}.
  Only .png .jpg .jpeg .webp .webm .mp4 .json get their own type; any other
  file is text/plain with Content-Disposition: attachment, so an uploaded
  page never renders. Evidence is streamed whole, past the snapshot size cap, and
  those 200s alone add img-src and media-src 'self' to the policy. A direct
  host with DASHBOARD_QA_EVIDENCE_DIR set serves the same URLs from that
  evidence root through lib/qa_evidence.py's serve_qa instead (see
  docs/architecture/qa.md);
- opens the directory once at startup (O_NOFOLLOW) and keeps that
  descriptor, so swapping the directory or an ancestor for a symlink later
  changes nothing;
- opens each file relative to that descriptor with O_NOFOLLOW and serves it
  only if it is a regular file with one link, so neither a symlink nor a
  hard link to a file elsewhere is served.

Settings come from the environment (the unit's EnvironmentFile):
TAILNET_IP, DASHBOARD_DIR, and DASHBOARD_PORT (default 8787, 1024-65535).
`--check` validates them, prints one line and exits.

Direct mode is on only when DASHBOARD_DB_PATH is set: the absolute path of
orch.db, a regular file. DASHBOARD_FACTORY_DIR, the absolute factory checkout
holding lib/dashboard_direct.py, is then required, and DASHBOARD_DB_TTL_SECONDS
(an integer from 1 to 60, default 3) is how long a build is served. Only then
is that checkout put on sys.path and its lib imported (it needs PyYAML), and
status.json, tickets.json, inbox.json, evals.json, the pages and the static assets are all
built in process from the database opened read-only instead of read from
DASHBOARD_DIR, which then holds QA evidence only. DASHBOARD_QA_EVIDENCE_DIR,
an absolute normalized path and only valid in direct mode, makes the server
read QA runs from orch.db and that evidence root instead of DASHBOARD_DIR/qa;
`--check` refuses it when it is missing, not a directory, or reached through a symlink. ORCH_POLL_LOG and ORCH_STATE_DIR mean what they mean for `orch
dashboard snapshot`, and poll health comes from the poll log's newest cycle-end
line. The actions below check against that same build. With no good build yet
those routes answer 503 {"error": "snapshot-unavailable"}. The server starts
the first build at startup, before any request. On SIGTERM, SIGINT or reload
the server interrupts reads and gives admitted mutations up to 15 seconds
to finish. A running refresh can finish in the remaining time before exit.
Every 10 seconds it checks the checkout HEAD. A new commit that passes
an isolated `--check` triggers a clean close and re-exec of the installed
script. `--check` also refuses a checkout whose lib lacks a method this script
calls. A failed check keeps the listener up and is retried after a minute.
`--check` also does one build.
DASHBOARD_REPLAY_ROOT optionally names an absolute, existing replay
directory with no symlink components, separate from DASHBOARD_DIR and not
/ or $HOME or an ancestor of $HOME. The server pins it at startup. It reads
the retained normalized stream files of exact job IDs in orch.db. With
GitHub actions on, GET /api/jobs/<job_id>/stream replays a job's stream as
server-sent events to the signed-in approver. Last-Event-ID resumes after
that seq, across the writer's rotation too. A running job is followed live.
The server checks for new records at least once a second, follows the
rotation, and sends a keepalive comment after 15 idle seconds. It sends
`event: end` only after the job finishes. It closes without one on server
drain, when the session is signed out or replaced, or when the job's replay
row vanishes or moves. Two rotations inside
one check skip the middle file. The raw events.jsonl and host paths are
never served. GET and HEAD /api/jobs/<job_id>/browser/frames/<frame_id>.jpg
serve a job's retained browser JPEG frames (up to 2 MiB, Cache-Control:
private, max-age=86400) under the same approver gate and replay-root
confinement. No session answers 401. An unlisted client or a non-approver
gets 403. Every other case answers 404.
GET /api/qa/runs/<run_id>, in direct mode with GitHub actions on, answers
the signed-in approver with one QA run's detail as JSON, on the session
cookie alone like the stream and frame routes, so the approver can open it
in the address bar: lib/qa_run_detail.py's read_qa_run_detail over orch.db
opened read-only, with DASHBOARD_QA_EVIDENCE_DIR, when set, as its evidence
root. The gate runs before the database is opened: an unlisted client is 403
forbidden-client, no session 401 no-session, a non-approver 403 not-approver.
Then a run id outside [0-9a-f]{32} is 400 bad-run-id, an unknown run 404
not-found, and a database that cannot be read 503 unavailable. Outside
direct mode the route is 404 not-found. A reported run's detail is cached
per run id for 60 seconds, at most 64 runs at a time, and served without
opening the database while its files are unchanged; after any commit the
run's state and ruling are checked first, so a run that left reported or was
ruled reads live. Every other state reads the database on each request.
POST /api/qa/runs/<run_id>/ruling, in direct mode with a settings spool,
takes {"ruling": "right" | "wrong", "reason": optional text of at most 2,000
characters} from the signed-in approver under the POST /api/settings gate.
A run id outside [0-9a-f]{32} is 400 bad-run-id, a bad body 400, an unknown
run 404 not-found and a run that has not reported 409 not-reported.
Otherwise it spools one qa-ruling request (actor = the session's login),
drops the run's cached detail and answers 202 {"queued": true, "id"}; once
applied, the run detail's ruling_request is that id. Without a
spool or outside direct mode the route is 404 not-found.
Without DASHBOARD_DB_PATH the direct-mode settings are ignored and nothing
outside the standard library is imported unless DASHBOARD_STEER_SPOOL is set.

GitHub actions (comments and the hold OK as the approver) are off unless
DASHBOARD_GITHUB_CLIENT_ID is set. Then DASHBOARD_APPROVER (a GitHub login)
and DASHBOARD_ACTION_CLIENTS (a comma list of tailnet IPv4 addresses, never
this node's own) are required, the process must not run as a bot account,
and POST is answered under /api only, to those clients only. The last
X-Forwarded-For hop is used as the client only when the TCP peer is this
node's TAILNET_IP or loopback and the kernel's socket table (/proc/net/tcp) shows that
peer socket established and owned by root, which is tailscaled (tailscale
serve's backend). A closed non-root socket's leftover timewait row reports
uid 0 and is not trusted. A tailnet IPv6 hop (fd7a:115c:a1e0::/48) counts as
the tailnet IPv4 address tailscaled's LocalAPI whois gives for that node, so a
device is the same client over either address family.
Bot accounts are not root, so their forged X-Forwarded-For is ignored;
X-Forwarded-For from any other peer is ignored too. Sign-in is
GitHub's OAuth device flow. Sessions persist in DASHBOARD_SESSION_STORE (an
absolute 0700 directory owned by the server user, opened once at startup), else
in the unit's StateDirectory (STATE_DIRECTORY). With neither they stay in this
process's memory and end when it restarts. In a store, each device's
session is persisted across restarts and reboots in a per-session file whose
GitHub token and CSRF secret are authenticated-encrypted with a random 256-bit
key held only in that device's HttpOnly cookie, and renewed on a sliding window
(DASHBOARD_SESSION_DAYS, default 90, 1-365). A session is not bound to one
address: it follows its device to any address in DASHBOARD_ACTION_CLIENTS and is
refused from every other. Neither the browser nor disk ever holds both the
ciphertext and the key, so no plaintext GitHub token is ever sent to a browser,
written to disk or logged. Multiple allowed devices stay signed in concurrently (up to 16).
POST /api/signout ends this browser's sessions; {"all": true} ends every
session, in memory and in the store, and every sign-in still under way. 500
session-store means that a session file could not be removed; {"all": true} has
then still ended everything else.
A GitHub 401 never ends a session. When GitHub refuses the token twice, the
server forgets it, in the store too, and answers {error: github,
github_status: 401} until the approver signs in again; a 401 that GitHub does
not repeat adds retry: true. When GitHub fails at a read of the PR head, the
issue or the repo labels, before anything was sent for it to write, the github
error adds sent: false. Without that field a write may have reached GitHub.
A comment that posts under another author does end
the session. A browser can send several session cookies (paths / and /api): the
one the request's X-Factory-CSRF belongs to is used, else the first whose
session still holds a GitHub token, else the first that opens one. A new sign-in
ends every session the browser sent, or fails with 500 session-store and sets no
cookie. Signing in or out leaves no other session cookie on either path.
Comments and OKs go only to tickets in the served status.json. With actions
off, /api/* is 404 and POST is refused exactly as before.

Device settings (enabled, slot_max, drain) are on only with actions on and
DASHBOARD_SETTINGS_SPOOL set: an absolute, existing directory that is not a
symlink and not group- or world-writable, opened once at startup like
DASHBOARD_DIR. POST /api/settings, from the signed-in approver, checks the
change against the device row in the served status.json and only writes a
request file <id>.json into that directory. The orch host applies it
(`orch settings apply`); this server never touches machines.yml or runs
anything. A body with target "routing" ({target, op: "save" or "reset",
expect, value for a save, plus optional pools and name on save}) keeps a
bare share map as value. The server checks for body-local faults, verifies
expect against routing_editor.version in status.json. An add-model
request ({target: "routing", op: "add-model", harness, model}) checks the
model token and known harness/model family compatibility without comparing
a version. Saves also check family compatibility for pool candidates.
Both request shapes have the MAX_REQUEST_BYTES limit. The orch host judges
routing policy and audits.
A body with target "intake" ({target, expect, value}, both booleans) pauses
or resumes the feeder's intake when expect is still intake.paused in
status.json. A body with target "orch" ({target, field, expect, value,
config}) changes one number listed in status.json orch_settings.fields, when
expect and config, the fingerprint of the settings the page showed, are still
the ones there. A body with target "restart" ({target, device,
component}) asks the orch host to restart one service on a device shown in
status.json, and one with target "update-code" ({target, device}) to bring
that device's checkout up to date; the orch host judges reach and ownership.
A job request ({target: "job", op: "stop", job_id}) stops the matching
live harness job through the settings applier.
An owner request passes a wait or flag to the driver or takes a batch back
after checking each item's owner and expectation in status.json.
Setting the spool without actions is a configuration error, and without it
/api/settings is 404.

DASHBOARD_STEER_SPOOL optionally names the waiter's ORCH_STEER_SPOOL.
It requires GitHub actions and DASHBOARD_ACTIONS_AUDIT. Use an absolute path
to an existing directory with no world access. Group access is allowed.
The installed server imports lib.steer_control from the direct-mode checkout.
Both startup and `--check` open the directory without following a final symlink.
The installer binds it read-write and exits 78 for an unsafe spool path or mode.

With the steer spool set, POST /api/jobs/<job_id>/steer steers a running
harness job. It needs the signed-in approver and the CSRF header. The job
must be a running, stoppable row in the served status.json whose job_parts
join to job_id. The body is {op, text?, pin_to_pr?}. The op is nudge, pause,
resume or stop, and a nudge needs non-blank text. The server writes the
request into the spool through lib.steer_control and answers 202 with
{id, job_id, op, status: "queued", pinned}. After queueing, pin_to_pr posts
the text as the approver's own comment on the job's PR, else its GitHub
issue. pinned is true only when that comment posted, and the answer then adds
pin_url. A pin that fails adds pin_error (no-text, no-target, the GitHub
error), github_status when GitHub sent an HTTP status, and retry as above. A
failed pin never undoes the queued request. Refusals are not-approver, bad-job-id, bad-keys, bad-op,
bad-text, reserved-body, bad-pin, bad-request, not-in-snapshot (404),
job-not-running (409) and spool (500). Each request
that reaches the handler appends one audit line with at, login, route,
job_id, op, pin_to_pr, result and, once queued, request_id, pinned,
pin_result and any github_status. The line never holds the text, comment
URL, token, cookie or CSRF. A refusal before the handler (no session, bad
CSRF, unlisted client) writes none. GET /api/session tells a signed-in
browser steer: true when the spool is set and the session is the approver.

Max's actions on a ticket that waits on him (merge OK, approve or split an
oversize plan, another round, answer, requeue, resume, close) are on only
with actions on and DASHBOARD_ACTIONS_AUDIT set: an absolute path to an
append-only JSONL file (if it exists, a regular file and not a symlink;
neither it nor its directory group- or world-writable), opened once at
startup. POST /api/act, from the signed-in approver, checks the ticket row
in the served status.json still has the state and wait reason the page
showed and still lists the action, builds the comment on the server, and
posts it as Max on the row's PR, else its issue. Blank or missing words
take the action's default line, labelled as default wording; answer,
change-criterion and request-changes refuse them. An expect_comment_id is a
GitHub comment id or a Linear comment UUID, and GitHub comment links stay
numeric-only. A merge OK re-reads the PR head first and posts nothing if it
moved. A Linear ticket with no PR has no comment target. With the settings
spool set, an action there that is neither head-bound nor stop-bound passes
the same checks, then the server writes its body as one `linear-act` request
for the orch host to post on the Linear issue and answers 202 {"id"}. Any
other action there, or any such ticket on a server without the spool, is
409 no-target. Every request that reaches the route with a valid session and
CSRF, posted, spooled or refused, appends one audit line (time, login,
ticket, action, expected state, head, result, url, plus request_id when
spooled; never the words, token, cookie or CSRF).
A request refused before that (no session, bad CSRF, wrong content type or
origin) writes none. Setting the audit file without actions is a
configuration error, and without it /api/act is 404.

POST /api/label {op: "ready" | "urgent" | "hold" | "release", ref: "<owner/repo>#<n>"},
on with /api/act, changes one GitHub label as the approver. `ready` adds a
project's ready label to an open GitHub blocker named by a waiting feeder item
in the served status.json (a blocked_by ticket with no note, matched casefolded;
else 404 not-in-snapshot), requiring the project's `ready` (409 no-ready-label)
and exact login membership in `ready.trusted` (403 not-trusted). `urgent` adds
`urgent` to a waiting GitHub feeder item (`waiting-blocked` or
`waiting-capacity` in status.json, else 404 not-in-snapshot; 409 linear-ticket
for a Linear project, 409 not-github for any other tracker). `hold` and
`release` add or remove a project's `hold` label on an open tracked GitHub PR
named in status.json's `tickets` (404 not-in-snapshot; 409 linear-ticket for a
Linear ticket or project, 409 not-github otherwise; 409 no-hold-rule without
`projects[].hold`; 403 not-hold-approver unless the signed-in login matches
`hold.approver_hash`, or one of `hold.approver_hashes`, casefolded). A Linear key ref is 400 linear-ref. Labels are
matched by their 16-hex sha256 `label_hash` (exact for `ready`, casefolded for
`urgent`, `hold`, `release`) across all repo label pages, and the hold approver
by its 16-hex casefolded sha256 `approver_hash`, so values shown redacted in
status.json still resolve. With his token the server reads the
issue or PR (409 pull-request / 409 not-pull-request, 409 closed), answers 200
`already` when no change is needed (including a 404 on DELETE after a race),
201 `labelled` on add (409 no-such-label if the repo lacks it) and 200
`removed` on delete. Every request that reaches `/api/label` with a valid
session and CSRF appends one audit line: time, login, op, ref, the shown label
and the result (`internal` on unexpected failure).

POST /api/label/state {ref: "<owner/repo>#<n>"}, on with actions (read-only,
not audited), applies the same hold checks and answers 200 {on, label} for
whether the open tracked GitHub PR currently carries the project's hold label.

Account sign-in from the Accounts panel is on only with the settings spool
and DASHBOARD_SIGNIN_RELAY set: an absolute, existing directory that is not
a symlink and gives others no access (the group may write: the push login
shares it), opened once at startup. POST /api/accounts/signin, from the
signed-in approver, checks the account and device pair against the served
status.json (declared, not a default or external account, no running job on
that device) and spools an `op: signin` request for the sign-in broker.
GET /api/accounts/signin?id= answers only the session that started the
attempt, with the broker's `<id>.relay` view re-checked field by field (a
URL or code outside the harness's pattern is dropped). POST
/api/accounts/signin/code writes one Claude paste code, once, as `<id>.code`;
/api/accounts/signin/cancel writes `<id>.cancel`. A code the broker has not
taken is removed after 120 seconds.

GET /api/ask?repo=&id=, with actions on, returns to the signed-in approver
(session and X-Factory-CSRF) the GitHub comment a status.json ticket row names
in wait.comment_id, or a tickets.json record of the same repo names as a
visit job's verdict, read with his token: id, author, created_at, url, text
(the body cut to 8000 characters), truncated and parsed. parsed holds the
questions (text, options, default, tag) of the whole body when the comment is
a kind=questions handoff. For a stop ask it holds the opening, the quotes
(speaker, link, text) and the options (name, consequence). For a kind=verdict
handoff it holds the header's verdict word and the findings (id, text), the
list items tagged `[blocking] f-<n>` outside fenced code, in body order.
Otherwise it is {}. An unnamed id is 404 before GitHub is called. A comment
is cached 60 seconds, and a session past 30 GitHub reads in a minute gets
429 rate-limited with retry_after.
"""

from __future__ import annotations

import base64
import collections
import contextlib
import gzip
import hashlib
import hmac
import http.client
import ipaddress
import itertools
import json
import math
import os
import pwd
import re
import secrets
import select
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal, NamedTuple
from unicodedata import category
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from lib.steer_control import SteerRequest


TAILNET = ipaddress.ip_network("100.64.0.0/10")
TAILNET6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
DEFAULT_PORT = 8787
DEFAULT_DB_TTL = 3
MAX_BYTES = 8 * 1024 * 1024
PAGES = (
    "index.html", "inbox.html", "backlog.html", "tickets.html", "ticket.html",
    "report.html", "machine.html", "accounts.html",
)
REDIRECTS = {
    "/job.html": "tickets.html",
    "/activity.html": "tickets.html",
    "/efficiency.html": "report.html",
    "/evals.html": "report.html",
    "/health.html": "machine.html",
    "/settings.html": "accounts.html",
    "/floor.html": "index.html",
    "/story.html": "ticket.html",
}
STATIC_ASSETS = ("app.css", "app.js", "auth.js")
STATIC_ROUTES = {
    **{f"/{name}": name for name in STATIC_ASSETS},
    **{f"/static/{name}": name for name in STATIC_ASSETS},
}
STATIC_CONTENT_TYPES = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "auth.js": "application/javascript; charset=utf-8",
}
ROUTES = {
    "/": "index.html",
    "/status.json": "status.json",
    "/tickets.json": "tickets.json",
    "/inbox.json": "inbox.json",
    "/evals.json": "evals.json",
    **{f"/{name}": name for name in PAGES},
}
JSON_READS = ("/status.json", "/tickets.json", "/inbox.json", "/evals.json")
CONTENT_TYPES = {
    "status.json": "application/json",
    "tickets.json": "application/json",
    "inbox.json": "application/json",
    "evals.json": "application/json",
    **{name: "text/html; charset=utf-8" for name in PAGES},
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    # External static assets under /static/ with strict script-src 'self' (no
    # 'unsafe-inline' for scripts). img-src/media-src 'self' allows inline QA
    # screenshots and videos served via /qa/runs/<run_id>/... on Mission Control.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
        "connect-src 'self'; img-src 'self'; media-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}
UNAVAILABLE = b'{"error": "snapshot-unavailable"}'
QA_RUNS = "/qa/runs/"
RUN_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
LANE = re.compile(r"lane-[1-9][0-9]*")
QA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".webm": "video/webm", ".mp4": "video/mp4", ".json": "application/json",
}
QA_HEADERS = dict(SECURITY_HEADERS)
QA_DOWNLOAD = ("text/plain; charset=utf-8", {**QA_HEADERS, "Content-Disposition": "attachment"})
QA_CHUNK = 1024 * 1024
_AUTH_JS = (
    "(function () {\n"
    "  'use strict';\n"
    "  var btn = document.getElementById('go');\n"
    "  var msg = document.getElementById('msg');\n"
    "  if (!btn || !msg) return;\n"
    "\n"
    "  function poll(sec) {\n"
    "    setTimeout(function () {\n"
    "      fetch('/api/signin/poll', {\n"
    "        method: 'POST',\n"
    "        credentials: 'same-origin',\n"
    "        headers: {'Content-Type': 'application/json'},\n"
    "        body: '{}'\n"
    "      })\n"
    "        .then(function (r) { return r.json(); })\n"
    "        .then(function (d) {\n"
    "          if (d.state === 'signed-in') { location.reload(); return; }\n"
    "          if (d.state === 'pending') { poll(sec); return; }\n"
    "          msg.textContent = 'Sign-in ' + (d.state || 'failed');\n"
    "        })\n"
    "        .catch(function () { msg.textContent = 'Sign-in error'; });\n"
    "    }, sec * 1000);\n"
    "  }\n"
    "\n"
    "  btn.addEventListener('click', function () {\n"
    "    btn.disabled = true;\n"
    "    msg.textContent = 'Starting sign-in...';\n"
    "    fetch('/api/signin', {\n"
    "      method: 'POST',\n"
    "      credentials: 'same-origin',\n"
    "      headers: {'Content-Type': 'application/json'},\n"
    "      body: '{}'\n"
    "    })\n"
    "      .then(function (r) { return r.json(); })\n"
    "      .then(function (d) {\n"
    "        if (!d.user_code) {\n"
    "          msg.textContent = 'Sign-in unavailable';\n"
    "          btn.disabled = false;\n"
    "          return;\n"
    "        }\n"
    "        msg.textContent = 'Enter code ' + d.user_code + ' at ' + d.verification_uri;\n"
    "        poll(Math.max(1, Number(d.interval) || 5));\n"
    "      })\n"
    "      .catch(function () {\n"
    "        msg.textContent = 'Sign-in failed';\n"
    "        btn.disabled = false;\n"
    "      });\n"
    "  });\n"
    "})();\n"
).encode("utf-8")
_AUTH_REQUIRED_HTML = (
    "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
    "<title>Factory Mission Control — Sign in</title>"
    "<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;padding:0 1rem;"
    "background:#0f1115;color:#e6e8ec}button{padding:.6rem 1rem;font-size:1rem;cursor:pointer}"
    "code{padding:.2rem .4rem;background:#1d2129;border-radius:4px}a{color:#7cb7ff}</style></head>"
    "<body><h1>Sign in required</h1><p>Authenticate with GitHub to view Factory Mission Control.</p>"
    "<div id='auth'><button id='go' type='button'>Sign in with GitHub</button></div><p id='msg'></p>"
    "<script src='/auth.js' defer></script></body></html>\n"
).encode("utf-8")


class ConfigError(ValueError):
    pass


def check_address(value: str | None) -> str:
    text = value or ""
    try:
        ok = (
            re.fullmatch(r"[0-9.]{7,15}", text) is not None
            and ipaddress.IPv4Address(text) in TAILNET
        )
    except ValueError:
        ok = False
    if not ok:
        raise ConfigError(
            "TAILNET_IP must be this node's tailnet IPv4 address (100.64.0.0/10)"
        )
    return text


def check_root(value: str | None, home: str | None) -> Path:
    if not value:
        raise ConfigError("DASHBOARD_DIR must be set to the pushed snapshot directory")
    if not os.path.isabs(value):
        raise ConfigError("DASHBOARD_DIR must be an absolute path")
    try:
        root = Path(value).resolve(strict=True)
    except (OSError, RuntimeError):
        raise ConfigError(f"DASHBOARD_DIR does not exist: {value}") from None
    if not root.is_dir():
        raise ConfigError(f"DASHBOARD_DIR is not a directory: {value}")
    if root == Path(root.anchor):
        raise ConfigError("DASHBOARD_DIR must not be /")
    if home:
        home_path = Path(home).resolve()
        if root == home_path or root in home_path.parents:
            raise ConfigError("DASHBOARD_DIR must not be $HOME or a directory above it")
    return root


def check_port(value: str | None) -> int:
    if value is None:
        return DEFAULT_PORT
    if re.fullmatch(r"[0-9]{1,5}", value) is None or not 1024 <= int(value) <= 65535:
        raise ConfigError("DASHBOARD_PORT must be a number from 1024 to 65535")
    return int(value)


GITHUB_API = "https://api.github.com"
GITHUB_WEB = "https://github.com"
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?")
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
BOT_USER = re.compile(r".*-bot|grok|box")


OAUTH_SCOPE = re.compile(r"[A-Za-z0-9:_-]+(?: [A-Za-z0-9:_-]+)*")


class DirectConfig(NamedTuple):
    db: Path
    factory: Path
    ttl: int
    replay_root: Path | None = None
    qa_evidence: Path | None = None


def _absolute_path(value: str) -> Path | None:
    if not value.startswith("/") or "\\" in value or "\0" in value:
        return None
    if any(part in ("", ".", "..") for part in value[1:].split("/")):
        return None
    return Path(value)


def check_replay_root(value: str, home: str | None, evidence: Path) -> Path:
    root = _absolute_path(value)
    if root is None:
        raise ConfigError("DASHBOARD_REPLAY_ROOT must be an unambiguous absolute directory path")
    try:
        home_path = Path(home or pwd.getpwuid(os.geteuid()).pw_dir).resolve()
    except (OSError, RuntimeError, ValueError, KeyError):
        raise ConfigError("Cannot validate DASHBOARD_REPLAY_ROOT against the home directory") from None
    if root == home_path or root in home_path.parents:
        raise ConfigError("DASHBOARD_REPLAY_ROOT must not be $HOME or a directory above it")
    if root.is_relative_to(evidence) or evidence.is_relative_to(root):
        raise ConfigError("DASHBOARD_REPLAY_ROOT must not overlap DASHBOARD_DIR")
    os.close(open_replay_root(root))
    return root


def check_direct(environ: dict[str, str], *, evidence: Path | None = None) -> DirectConfig | None:
    qa_evidence = environ.get("DASHBOARD_QA_EVIDENCE_DIR", "")
    db = environ.get("DASHBOARD_DB_PATH", "")
    if qa_evidence and not db:
        raise ConfigError("DASHBOARD_QA_EVIDENCE_DIR needs direct mode (DASHBOARD_DB_PATH)")
    if not db:
        return None
    if qa_evidence and (not os.path.isabs(qa_evidence) or os.path.normpath(qa_evidence) != qa_evidence):
        raise ConfigError("DASHBOARD_QA_EVIDENCE_DIR must be an absolute normalized path")
    if not os.path.isabs(db):
        raise ConfigError("DASHBOARD_DB_PATH must be an absolute path")
    if not os.path.isfile(db):
        raise ConfigError(f"DASHBOARD_DB_PATH is not a file: {db}")
    factory = environ.get("DASHBOARD_FACTORY_DIR", "")
    if not factory:
        raise ConfigError("DASHBOARD_DB_PATH needs DASHBOARD_FACTORY_DIR, the factory checkout")
    if not os.path.isabs(factory):
        raise ConfigError("DASHBOARD_FACTORY_DIR must be an absolute path")
    if not os.path.isfile(os.path.join(factory, "lib", "dashboard_direct.py")):
        raise ConfigError(f"DASHBOARD_FACTORY_DIR has no lib/dashboard_direct.py: {factory}")
    ttl = environ.get("DASHBOARD_DB_TTL_SECONDS", "").strip() or str(DEFAULT_DB_TTL)
    if re.fullmatch(r"[0-9]{1,2}", ttl) is None or not 1 <= int(ttl) <= 60:
        raise ConfigError("DASHBOARD_DB_TTL_SECONDS must be an integer from 1 to 60")
    replay = environ.get("DASHBOARD_REPLAY_ROOT", "")
    replay_root = None
    if replay:
        if evidence is None:
            evidence = check_root(environ.get("DASHBOARD_DIR"), environ.get("HOME"))
        replay_root = check_replay_root(replay, environ.get("HOME"), evidence)
    return DirectConfig(
        Path(db), Path(factory), int(ttl), replay_root, Path(qa_evidence) if qa_evidence else None
    )


class ActionsConfig(NamedTuple):
    client_id: str
    approver: str
    clients: frozenset[ipaddress.IPv4Address]
    api_base: str = GITHUB_API
    web_base: str = GITHUB_WEB
    settings_spool: Path | None = None
    audit: Path | None = None
    signin_relay: Path | None = None
    https: bool = False
    oauth_scope: str = "repo"
    require_auth_reads: bool = False
    own_address: str | None = None
    session_store: Path | None = None
    session_seconds: int = 12 * 3600
    steer_spool: Path | None = None


def check_spool(value: str) -> Path:
    if not os.path.isabs(value):
        raise ConfigError("DASHBOARD_SETTINGS_SPOOL must be an absolute path")
    try:
        info = os.lstat(value)
    except OSError:
        raise ConfigError(f"DASHBOARD_SETTINGS_SPOOL does not exist: {value}") from None
    if stat.S_ISLNK(info.st_mode):
        raise ConfigError("DASHBOARD_SETTINGS_SPOOL must not be a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError(f"DASHBOARD_SETTINGS_SPOOL is not a directory: {value}")
    if info.st_mode & 0o022:
        raise ConfigError("DASHBOARD_SETTINGS_SPOOL must not be group- or world-writable")
    return Path(value)


def check_private_dir(key: str, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ConfigError(f"{key} must be an absolute path")
    try:
        info = os.lstat(path)
    except OSError:
        raise ConfigError(f"{key} does not exist: {value}") from None
    if stat.S_ISLNK(info.st_mode):
        raise ConfigError(f"{key} must not be a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError(f"{key} is not a directory: {value}")
    if info.st_mode & 0o007:
        raise ConfigError(f"{key} must give the world no access")
    return path


def check_audit(value: str) -> Path:
    if not os.path.isabs(value):
        raise ConfigError("DASHBOARD_ACTIONS_AUDIT must be an absolute path")
    path = Path(value)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    except OSError:
        raise ConfigError(f"DASHBOARD_ACTIONS_AUDIT cannot be read: {value}") from None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise ConfigError("DASHBOARD_ACTIONS_AUDIT must not be a symlink")
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"DASHBOARD_ACTIONS_AUDIT is not a regular file: {value}")
        if info.st_mode & 0o022:
            raise ConfigError("DASHBOARD_ACTIONS_AUDIT must not be group- or world-writable")
    try:
        parent = os.stat(path.parent)
    except OSError:
        raise ConfigError(f"DASHBOARD_ACTIONS_AUDIT's directory does not exist: {value}") from None
    if parent.st_mode & 0o022:
        raise ConfigError(
            "DASHBOARD_ACTIONS_AUDIT's directory must not be group- or world-writable"
        )
    return path


def check_session_store(value: str) -> Path:
    if not os.path.isabs(value):
        raise ConfigError("DASHBOARD_SESSION_STORE must be an absolute path")
    try:
        info = os.lstat(value)
    except OSError:
        raise ConfigError(f"DASHBOARD_SESSION_STORE does not exist: {value}") from None
    if stat.S_ISLNK(info.st_mode):
        raise ConfigError("DASHBOARD_SESSION_STORE must not be a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError(f"DASHBOARD_SESSION_STORE is not a directory: {value}")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise ConfigError(
            "DASHBOARD_SESSION_STORE must be mode 0700: owner read, write and search only"
        )
    if info.st_uid != os.geteuid():
        raise ConfigError("DASHBOARD_SESSION_STORE must be owned by the service user")
    return Path(value)


def check_session_days(value: str, *, persistent: bool) -> int:
    if not value:
        return DEFAULT_PERSISTENT_SESSION_DAYS * 86400 if persistent else SESSION_SECONDS
    if not value.isdigit() or not (MIN_SESSION_DAYS <= int(value) <= MAX_SESSION_DAYS):
        raise ConfigError(
            f"DASHBOARD_SESSION_DAYS must be an integer between {MIN_SESSION_DAYS} and {MAX_SESSION_DAYS}"
        )
    return int(value) * 86400


def check_actions(
    environ: dict[str, str], own_address: str, process_user: str
) -> ActionsConfig | None:
    client_id = environ.get("DASHBOARD_GITHUB_CLIENT_ID", "")
    spool = environ.get("DASHBOARD_SETTINGS_SPOOL", "")
    audit = environ.get("DASHBOARD_ACTIONS_AUDIT", "")
    relay = environ.get("DASHBOARD_SIGNIN_RELAY", "")
    steer = environ.get("DASHBOARD_STEER_SPOOL", "")
    session_store = environ.get("DASHBOARD_SESSION_STORE", "")
    session_days = environ.get("DASHBOARD_SESSION_DAYS", "").strip()
    if not client_id:
        for name, value in (("DASHBOARD_SETTINGS_SPOOL", spool),
                            ("DASHBOARD_STEER_SPOOL", steer),
                            ("DASHBOARD_ACTIONS_AUDIT", audit),
                            ("DASHBOARD_SIGNIN_RELAY", relay),
                            ("DASHBOARD_SESSION_STORE", session_store),
                            ("DASHBOARD_SESSION_DAYS", session_days)):
            if value:
                raise ConfigError(f"{name} needs GitHub actions (DASHBOARD_GITHUB_CLIENT_ID)")
        return None
    if CLIENT_ID.fullmatch(client_id) is None:
        raise ConfigError("DASHBOARD_GITHUB_CLIENT_ID is not an OAuth App client id")
    for user in (environ.get("USER", ""), process_user):
        if BOT_USER.fullmatch(user):
            raise ConfigError(
                f"GitHub actions must not run as the bot account {user!r}; "
                "run this server as its own user (README \"Dashboard\")"
            )
    approver = environ.get("DASHBOARD_APPROVER", "")
    if LOGIN.fullmatch(approver) is None:
        raise ConfigError("DASHBOARD_APPROVER must be the approver's GitHub login")
    entries = [item.strip() for item in environ.get("DASHBOARD_ACTION_CLIENTS", "").split(",")]
    if entries == [""]:
        raise ConfigError("DASHBOARD_ACTION_CLIENTS must list the approver's tailnet IPv4 addresses")
    clients = set()
    for entry in entries:
        try:
            check_address(entry)
        except ConfigError:
            raise ConfigError(
                f"DASHBOARD_ACTION_CLIENTS entry {entry!r} is not a tailnet IPv4 address"
            ) from None
        if entry == own_address:
            raise ConfigError(
                "DASHBOARD_ACTION_CLIENTS must not hold this node's own TAILNET_IP"
            )
        clients.add(ipaddress.IPv4Address(entry))
    if steer and not audit:
        raise ConfigError("DASHBOARD_STEER_SPOOL needs DASHBOARD_ACTIONS_AUDIT")
    if relay and not spool:
        raise ConfigError("DASHBOARD_SIGNIN_RELAY needs DASHBOARD_SETTINGS_SPOOL")
    https = environ.get("DASHBOARD_HTTPS", "").strip().lower() in ("1", "true", "yes")
    oauth_scope = environ.get("DASHBOARD_OAUTH_SCOPE", "repo").strip()
    if not oauth_scope or OAUTH_SCOPE.fullmatch(oauth_scope) is None:
        raise ConfigError("DASHBOARD_OAUTH_SCOPE must name GitHub OAuth scopes")
    require_auth_reads = (
        environ.get("DASHBOARD_REQUIRE_AUTH_READS", "").strip().lower() in ("1", "true", "yes")
    )
    session_store = session_store or environ.get("STATE_DIRECTORY", "")
    checked_store = check_session_store(session_store) if session_store else None
    session_seconds = check_session_days(session_days, persistent=checked_store is not None)
    return ActionsConfig(client_id, approver, frozenset(clients),
                         settings_spool=check_spool(spool) if spool else None,
                         audit=check_audit(audit) if audit else None,
                         signin_relay=check_private_dir("DASHBOARD_SIGNIN_RELAY", relay) if relay else None,
                         steer_spool=check_private_dir("DASHBOARD_STEER_SPOOL", steer) if steer else None,
                         https=https,
                         oauth_scope=oauth_scope,
                         require_auth_reads=require_auth_reads,
                         own_address=own_address,
                         session_store=checked_store,
                         session_seconds=session_seconds)


def current_user() -> str:
    return pwd.getpwuid(os.geteuid()).pw_name


def load_config(
    environ: dict[str, str], process_user: str | None = None
) -> tuple[str, int, Path, DirectConfig | None, ActionsConfig | None]:
    host = check_address(environ.get("TAILNET_IP"))
    port = check_port(environ.get("DASHBOARD_PORT"))
    root = check_root(environ.get("DASHBOARD_DIR"), environ.get("HOME"))
    return (
        host,
        port,
        root,
        check_direct(environ, evidence=root),
        check_actions(environ, host, current_user() if process_user is None else process_user),
    )


NOFOLLOW = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def open_root(root: Path) -> int:
    """Open the served directory once, without following a symlink at its
    last component, and return the descriptor. Files are then opened
    relative to it, so replacing the directory or any ancestor of it with a
    symlink after startup cannot change what is served."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(fd), os.stat(root, follow_symlinks=False)):
            raise OSError(f"{root} changed while it was opened")
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_replay_root(root: Path) -> int:
    if _absolute_path(str(root)) is None:
        raise ConfigError("DASHBOARD_REPLAY_ROOT must be an unambiguous absolute directory path")
    flags = os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW
    try:
        fd = os.open("/", flags)
        try:
            for part in root.parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise
    except (OSError, ValueError):
        raise ConfigError("DASHBOARD_REPLAY_ROOT must be an existing directory without symlink components") from None


class QaRoute(NamedTuple):
    run_id: str
    lane: tuple[str, ...]
    content_type: str
    headers: dict[str, str]

    @property
    def parts(self) -> tuple[str, ...]:
        return ("qa", self.run_id, *(self.lane or ("index.html",)))


def qa_route(path: str) -> QaRoute | None:
    parts = [urllib.parse.unquote(part) for part in path[len(QA_RUNS):].split("/")]
    if any(not part or part.startswith(".") or any(c in part for c in "/\\\0") for part in parts):
        return None
    run_id, *rest = parts
    if RUN_ID.fullmatch(run_id) is None:
        return None
    if not rest:
        return QaRoute(run_id, (), "text/html; charset=utf-8", QA_HEADERS)
    if len(rest) < 2 or LANE.fullmatch(rest[0]) is None:
        return None
    suffix = os.path.splitext(rest[-1])[1].lower()
    content_type, headers = (QA_TYPES[suffix], QA_HEADERS) if suffix in QA_TYPES else QA_DOWNLOAD
    return QaRoute(run_id, tuple(rest), content_type, headers)


OPEN_UNDER_RETRIES = 4


def open_under(root_fd: int, parts: tuple[str, ...]) -> int | None:
    for _ in range(OPEN_UNDER_RETRIES + 1):
        fd = root_fd
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW, dir_fd=fd)
                if fd != root_fd:
                    os.close(fd)
                fd = child
            # O_NONBLOCK so a FIFO planted under the name cannot hang the open.
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | NOFOLLOW, dir_fd=fd)
        except OSError:
            return None
        finally:
            if fd != root_fd:
                os.close(fd)
        try:
            info = os.fstat(leaf)
        except OSError:
            os.close(leaf)
            return None
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            return leaf
        os.close(leaf)
        # Concurrent atomic replace drops the opened inode's link count to 0.
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 0):
            return None
    return None


REPLAY_LINE_LIMIT = 1024 * 1024
REPLAY_POLL_SECONDS = 0.5
REPLAY_KEEPALIVE_SECONDS = 15
LAST_EVENT_ID = re.compile(r"0|[1-9][0-9]{0,17}")
JOB_STREAM = re.compile(r"/api/jobs/([^/]+)/stream")
BROWSER_FRAME_MAX_BYTES = 2 * 1024 * 1024
BROWSER_FRAME_HEADERS = {**SECURITY_HEADERS, "Cache-Control": "private, max-age=86400"}
FRAME_ID = re.compile(r"[0-9]{1,8}")
JOB_BROWSER_FRAME = re.compile(r"/api/jobs/([^/]+)/browser/frames/([^/]+)\.jpg")
STEER_PATH = re.compile(r"/api/jobs/([^/]+)/steer")
QA_RUN_DETAIL_PATH = re.compile(r"/api/qa/runs/([^/]+)")
QA_RUN_DETAIL_ID = re.compile(r"[0-9a-f]{32}")
QA_RULING_PATH = re.compile(r"/api/qa/runs/([^/]+)/ruling")
QA_RULING_REASON_LIMIT = 2000


class _Tail:
    def __init__(self, handle: BinaryIO, identity: tuple[int, int]):
        self.handle = handle
        self.identity = identity
        self.skipping = False

    @classmethod
    def of(cls, handle: BinaryIO) -> _Tail:
        info = os.fstat(handle.fileno())
        return cls(handle, (info.st_dev, info.st_ino))


def replay_frames(tails: Iterable[_Tail], after: int) -> Iterator[tuple[int, bytes]]:
    for tail in tails:
        handle = tail.handle
        while True:
            start = handle.tell()
            line = handle.readline(REPLAY_LINE_LIMIT + 1)
            if not line:
                break
            if tail.skipping:
                tail.skipping = not line.endswith(b"\n")
                continue
            if not line.endswith(b"\n"):
                if len(line) <= REPLAY_LINE_LIMIT:
                    handle.seek(start)
                    break
                tail.skipping = True
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            seq = record.get("seq") if isinstance(record, dict) else None
            if type(seq) is not int or seq <= after:
                continue
            try:
                data = json.dumps(record, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
            except ValueError:
                continue
            after = seq
            yield seq, f"id: {seq}\ndata: {data}\n\n".encode()


class _Replay(NamedTuple):
    finished_at: int | float | None
    parts: tuple[str, ...]
    rotated: BinaryIO | None
    current: BinaryIO | None


class _BrowserFrame(NamedTuple):
    handle: BinaryIO
    size: int


class _ReplaySource:
    def __init__(self, source: DirectSource, replay_root: Path):
        self.source = source
        self.root = replay_root
        self.root_fd = open_replay_root(replay_root)

    def close(self) -> None:
        if self.root_fd >= 0:
            fd, self.root_fd = self.root_fd, -1
            os.close(fd)

    def lookup(self, job_id: str) -> tuple[tuple[str, ...], int | float | None] | None:
        metadata = self.source.replay_metadata(job_id)
        if metadata is None:
            return None
        directory, finished_at = metadata
        path = _absolute_path(directory)
        if path is None or path == self.root or not path.is_relative_to(self.root):
            return None
        return path.relative_to(self.root).parts, finished_at

    @contextlib.contextmanager
    def open(self, job_id: str) -> Iterator[_Replay | None]:
        if self.root_fd < 0 or not isinstance(job_id, str) or RUN_ID.fullmatch(job_id) is None:
            yield None
            return
        metadata = self.lookup(job_id)
        if metadata is None:
            yield None
            return
        parts, finished_at = metadata
        with contextlib.ExitStack() as stack:
            current, rotated = (self.open_file(parts, name) for name in ("stream.jsonl", "stream.jsonl.1"))
            for handle in (rotated, current):
                if handle is not None:
                    stack.enter_context(handle)
            yield _Replay(finished_at, parts, rotated, current) if rotated or current else None

    @contextlib.contextmanager
    def open_browser_frame(self, job_id: str, frame_id: str) -> Iterator[_BrowserFrame | None]:
        if (
            self.root_fd < 0
            or not isinstance(job_id, str)
            or RUN_ID.fullmatch(job_id) is None
            or not isinstance(frame_id, str)
            or FRAME_ID.fullmatch(frame_id) is None
        ):
            yield None
            return
        metadata = self.lookup(job_id)
        if metadata is None:
            yield None
            return
        parts, _ = metadata
        handle = self.open_file((*parts, "browser", "frames"), f"{frame_id}.jpg")
        if handle is None:
            yield None
            return
        with handle:
            try:
                size = os.fstat(handle.fileno()).st_size
            except OSError:
                yield None
                return
            if size < 0 or size > BROWSER_FRAME_MAX_BYTES:
                yield None
                return
            yield _BrowserFrame(handle, size)

    def open_file(self, parts: tuple[str, ...], name: str) -> BinaryIO | None:
        try:
            fd = open_under(self.root_fd, (*parts, name))
        except (OSError, ValueError):
            return None
        if fd is None:
            return None
        try:
            return os.fdopen(fd, "rb")
        except OSError:
            with contextlib.suppress(OSError):
                os.close(fd)
            return None


def follow_replay(
    source: _ReplaySource,
    job_id: str,
    replay: _Replay,
    after: int,
    wfile: BinaryIO,
    connection: socket.socket,
    draining: threading.Event,
    held: Callable[[], bool],
) -> None:
    tail: _Tail | None = None

    def advance(current: BinaryIO | None, rotated: Callable[[], BinaryIO | None]) -> bool:
        nonlocal after, tail
        tails = [tail] if tail else []
        fresh = _Tail.of(current) if current else None
        if fresh and tail and fresh.identity == tail.identity:
            current.close()
        else:
            older = rotated()
            tails += [_Tail.of(older)] if older else []
            tails += [fresh] if fresh else []
        unique = [t for i, t in enumerate(tails) if all(t.identity != k.identity for k in tails[:i])]
        sent = False
        for after, frame in replay_frames(unique, after):
            wfile.write(frame)
            sent = True
        for t in tails:
            if t is not unique[-1]:
                t.handle.close()
        tail = unique[-1] if unique else None
        return sent

    try:
        advance(replay.current, lambda: replay.rotated)
        finished = replay.finished_at is not None
        quiet = time.monotonic()
        hangup = select.poll()
        hangup.register(connection, select.POLLIN)
        while not finished:
            if hangup.poll(REPLAY_POLL_SECONDS * 1000) or draining.is_set() or not held():
                return
            metadata = source.lookup(job_id)
            if metadata is None or metadata[0] != replay.parts:
                return
            finished = metadata[1] is not None
            current = source.open_file(replay.parts, "stream.jsonl")
            if advance(current, lambda: source.open_file(replay.parts, "stream.jsonl.1")):
                quiet = time.monotonic()
            elif time.monotonic() - quiet >= REPLAY_KEEPALIVE_SECONDS:
                wfile.write(b": keepalive\n\n")
                quiet = time.monotonic()
        wfile.write(b"event: end\ndata: {}\n\n")
        wfile.flush()
    except OSError:
        return
    finally:
        if tail:
            tail.handle.close()


def read_snapshot_file(root_fd: int, name: str) -> bytes | None:
    fd = open_under(root_fd, (name,))
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as handle:
        if os.fstat(handle.fileno()).st_size > MAX_BYTES:
            return None
        return handle.read(MAX_BYTES + 1)[:MAX_BYTES]


class SnapshotUnavailable(Exception):
    pass


class DirSource:
    def __init__(self, root_fd: int):
        self.root_fd = root_fd

    def read(self, name: str) -> bytes | None:
        data = read_snapshot_file(self.root_fd, name)
        if data is None and name == "auth.js":
            try:
                os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
            except FileNotFoundError:
                return _AUTH_JS
        return data


ENTRY_SCRIPT = Path(__file__).resolve()
CHECKOUT_POLL_SECONDS = 10
CHECKOUT_RETRY_SECONDS = 60
CHECKOUT_CHECK_TIMEOUT = 30
SCRIPT_WARNING = "Dashboard HTTP script differs from checkout. Run dashboard-http-service.sh install as root."


def _script_digest(path: Path) -> bytes | None:
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").digest()
    except OSError:
        return None


def checkout_preflight() -> str | None:
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(ENTRY_SCRIPT), "--check"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=CHECKOUT_CHECK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return f"--check timed out after {CHECKOUT_CHECK_TIMEOUT}s"
    except OSError as exc:
        return str(exc)
    if result.returncode:
        detail = " ".join(result.stderr[-512:].decode(errors="replace").split())
        return f"--check exited {result.returncode}: {detail}"
    return None


class DirectCheckout:
    def __init__(self, factory: Path):
        if str(factory) not in sys.path:
            sys.path.insert(0, str(factory))
        try:
            from lib.health import checkout_sha
        except Exception as exc:
            raise ConfigError(
                f"DASHBOARD_FACTORY_DIR's lib does not import: {type(exc).__name__}: {exc}"
            ) from None
        self.factory = factory
        self._checkout_sha = checkout_sha
        self.loaded_sha = checkout_sha(factory)
        self._installed_digest = _script_digest(ENTRY_SCRIPT)
        self._failed_sha: str | None = None
        self._retry_at = 0.0
        self.reload_sha: str | None = None

    def script_health(self) -> dict[str, str]:
        current = _script_digest(self.factory / "deploy" / "factory-dashboard-http.py")
        if current is None or self._installed_digest is None:
            return {"status": "unknown"}
        if current != self._installed_digest:
            return {"status": "different", "warning": SCRIPT_WARNING}
        return {"status": "matched"}

    def valid_update(self) -> str | None:
        candidate = self._checkout_sha(self.factory)
        if candidate is None or candidate == self.loaded_sha:
            return None
        if candidate == self._failed_sha and time.monotonic() < self._retry_at:
            return None
        failure = checkout_preflight()
        if failure is not None:
            self._failed_sha = candidate
            self._retry_at = time.monotonic() + CHECKOUT_RETRY_SECONDS
            print(f"factory-dashboard-http: checkout {candidate} failed preflight: {failure}",
                  file=sys.stderr, flush=True)
            return None
        return candidate if self._checkout_sha(self.factory) == candidate else None

    def watch(
        self,
        stop: threading.Event,
        shutdown: Callable[[], None],
        *,
        busy: Callable[[], bool] | None = None,
    ) -> None:
        while not stop.wait(CHECKOUT_POLL_SECONDS):
            if busy is not None and busy():
                continue
            candidate = self.valid_update()
            if candidate is not None and not stop.is_set():
                if busy is not None and busy():
                    continue
                self.reload_sha = candidate
                shutdown()
                return


class DirectSource:
    def __init__(
        self, config: DirectConfig, report: Callable[[str], None] | None = None,
        *, checkout: DirectCheckout | None = None,
    ):
        checkout = checkout or DirectCheckout(config.factory)
        try:
            from lib import dashboard_direct
        except Exception as exc:
            raise ConfigError(
                f"DASHBOARD_FACTORY_DIR's lib does not import: {type(exc).__name__}: {exc}"
            ) from None
        try:
            details = dashboard_direct.QaRunDetails(config.db, config.qa_evidence)
            self._unavailable = dashboard_direct.SnapshotUnavailable
            snapshot = dashboard_direct.DirectSnapshot(
                config.db, ttl=config.ttl, script_health=checkout.script_health,
                **({} if report is None else {"report": report}),
            )
            self._snapshot_read = snapshot.read
            self._replay_metadata = snapshot.replay_metadata
            self._warm = snapshot.warm
            self._snapshot_close = snapshot.close
            self._qa_read = details.read
            self._qa_forget = details.forget
            self._qa_close = details.close
        except AttributeError as exc:
            raise ConfigError(f"DASHBOARD_FACTORY_DIR's lib does not match this script: {exc}") from None

    def read(self, name: str) -> bytes | None:
        try:
            return self._snapshot_read(name)
        except self._unavailable as exc:
            raise SnapshotUnavailable(str(exc)) from None

    def replay_metadata(self, job_id: str) -> tuple[str, int | float | None] | None:
        return self._replay_metadata(job_id)

    def qa_run_detail(self, run_id: str) -> dict | None:
        try:
            return self._qa_read(run_id)
        except self._unavailable:
            raise ApiError(503, "unavailable") from None

    def forget_qa_run(self, run_id: str) -> None:
        self._qa_forget(run_id)

    def warm(self) -> None:
        self._warm()

    def close(self) -> None:
        self._qa_close()
        self._snapshot_close()


class DirectEvidence:
    def __init__(self, config: DirectConfig):
        try:
            from lib import qa_evidence
        except Exception as exc:
            raise ConfigError(
                f"DASHBOARD_FACTORY_DIR's lib does not import: {type(exc).__name__}: {exc}"
            ) from None
        self.lib = qa_evidence
        self.db = config.db
        self.root = config.qa_evidence

    def check_root(self) -> None:
        try:
            os.close(self.lib.open_evidence_root(self.root))
        except OSError:
            raise ConfigError(
                "DASHBOARD_QA_EVIDENCE_DIR is missing, not a directory, or reached through a symlink: "
                f"{self.root}"
            ) from None

    def serve(self, route: QaRoute) -> contextlib.AbstractContextManager[object]:
        return self.lib.serve_qa(self.db, self.root, route.run_id, route.lane)


SESSION_SECONDS = 12 * 3600
DEFAULT_PERSISTENT_SESSION_DAYS = 90
MIN_SESSION_DAYS = 1
MAX_SESSION_DAYS = 365
SESSION_RENEW_SECONDS = 24 * 3600
MAX_SESSIONS = 16
MAX_SESSION_FILE = 4096
MAX_SENT_COOKIES = 24  # each one can cost a session file read
MAX_WHOIS_BYTES = 1024 * 1024
SESSION_FILE = re.compile(r"[0-9a-f]{32}\.json")
MAX_FLOWS = 4
MAX_COMMENT = 65536
MAX_REQUEST = 512 * 1024
GITHUB_TIMEOUT = 10
REQUEST_DRAIN_SECONDS = GITHUB_TIMEOUT + 5
REPO = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
SHA = re.compile(r"[0-9a-f]{40}")
REFUSED_FIRST_LINE = re.compile(r"\s*(?:<!--\s*orch:v1\b|`orch:v1\b|/ok\b)")
OAUTH_APP_TOKEN = re.compile(r"gho_[A-Za-z0-9]+")
MAX_PENDING = 20
NUDGE_FILE = ".nudge"
MAX_NUDGES = 20
MAX_REQUEST_BYTES = 80 * 1024
REQUEST_FILE = re.compile(r"([A-Za-z0-9_-]{16,64})\.json")
DEVICE_ERRORS = {
    "authorization_pending": "pending",
    "slow_down": "pending",
    "expired_token": "expired",
    "access_denied": "refused",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, **extra: str | int):
        super().__init__(code)
        self.status = status
        self.body = {"error": code, **extra}
        self.github_status = extra.get("github_status")


class GitHubError(Exception):
    def __init__(self, status: int):
        super().__init__(f"github answered {status}")
        self.status = status


GITHUB_HINT = "OAuth app may need approval for this org / SSO"
HINTED_STATUSES = frozenset({403, 404})


def github_failure(exc: GitHubError) -> ApiError:
    hint = {"hint": GITHUB_HINT} if exc.status in HINTED_STATUSES else {}
    return ApiError(502, "github", github_status=exc.status, **hint)


def pull_sha(pull: dict) -> str | None:
    head = pull.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    return sha if isinstance(sha, str) and SHA.fullmatch(sha) else None


class Target(NamedTuple):
    repo: str
    number: int
    kind: str  # "issue" or "pull"


class Flow:
    def __init__(self, device_code: str, interval: float, expires_at: float):
        self.device_code = device_code
        self.interval = interval
        self.expires_at = expires_at
        self.next_poll = 0.0


class Session(NamedTuple):
    session_id: str
    login: str
    token: str
    csrf: str
    expires_at: float
    key_digest: bytes | None = None
    created_ns: int = 0
    wall_expires_at: int = 0
    cookie_key: bytes | None = None  # only on the copy a request holds, never in Actions.sessions


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: object) -> bytes | None:
    if not isinstance(text, str) or not text:
        return None
    pad = "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + pad)
    except ValueError:
        return None
    return raw if _b64e(raw) == text else None


def _parse_session_cookie(raw: str | None) -> tuple[str, bytes | None] | None:
    if not isinstance(raw, str) or not raw:
        return None
    if "." not in raw:
        return raw, None
    session_id, _, rest = raw.partition(".")
    if not session_id or "." in rest:
        return None
    key = _b64d(rest)
    if key is None or len(key) != 32:
        return None
    return session_id, key


def _session_id_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _session_slot(session_id: str) -> str:
    return _session_id_hash(session_id)[:32]


def _derive_session_keys(cookie_key: bytes, salt: bytes) -> tuple[bytes, bytes]:
    prk = hmac.new(salt, cookie_key, hashlib.sha256).digest()
    enc_key = hmac.new(prk, b"factory-session-enc-v1\x01", hashlib.sha256).digest()
    mac_key = hmac.new(prk, b"factory-session-mac-v1\x01", hashlib.sha256).digest()
    return enc_key, mac_key


def _xor_keystream(enc_key: bytes, data: bytes) -> bytes:
    stream = bytearray()
    counter = 1
    while len(stream) < len(data):
        stream.extend(hmac.new(enc_key, counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(a ^ b for a, b in zip(data, stream))


def _session_aad(
    id_hash: str, login: str, client_ip: str, created_ns: int, expires_at: int
) -> bytes:
    return json.dumps(
        {
            "v": 1,
            "id": id_hash,
            "login": login,
            "client_ip": client_ip,
            "created_ns": created_ns,
            "expires_at": expires_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


class SessionStore:
    """Fd-pinned 0700 directory storing per-device sessions sealed under each
    device's HttpOnly cookie key. Plaintext GitHub tokens and CSRF secrets
    never touch disk."""

    def __init__(self, path: Path):
        self.fd = open_root(path)
        self.lock = threading.Lock()

    def save(
        self,
        session_id: str,
        cookie_key: bytes,
        *,
        login: str,
        token: str,
        csrf: str,
        created_ns: int,
        expires_at: int,
        now: float | None = None,
        replaces: Iterable[str] = (),
    ) -> set[str]:
        slot = _session_slot(session_id)
        replaced = {_session_slot(old) for old in replaces} - {slot}
        id_hash = _session_id_hash(session_id)
        salt = secrets.token_bytes(16)
        enc_key, mac_key = _derive_session_keys(cookie_key, salt)
        plaintext = json.dumps({"token": token, "csrf": csrf}, separators=(",", ":")).encode("utf-8")
        ciphertext = _xor_keystream(enc_key, plaintext)
        aad = _session_aad(id_hash, login, "", created_ns, expires_at)
        tag = hmac.new(mac_key, aad + b"\x00" + salt + ciphertext, hashlib.sha256).digest()
        envelope = {
            "v": 1,
            "login": login,
            "client_ip": "",  # older files name an address, and older servers need the key
            "created_ns": created_ns,
            "expires_at": expires_at,
            "salt": _b64e(salt),
            "ct": _b64e(ciphertext),
            "tag": _b64e(tag),
        }
        data = (json.dumps(envelope, sort_keys=True) + "\n").encode("utf-8")
        final = f"{slot}.json"
        temp = f".{slot}.{secrets.token_hex(6)}.tmp"
        wall = time.time() if now is None else now
        with self.lock:
            evicted = self._prune_locked(wall, keep={slot, *replaced})
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW
                with os.fdopen(os.open(temp, flags, 0o600, dir_fd=self.fd), "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.rename(temp, final, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                os.fsync(self.fd)
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(temp, dir_fd=self.fd)
                raise
            failed: OSError | None = None
            for old in replaced:
                try:
                    os.unlink(f"{old}.json", dir_fd=self.fd)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    failed = exc
            if failed is not None:
                # An old session is still usable, so the new one must not look like it replaced it.
                with contextlib.suppress(OSError):
                    os.unlink(final, dir_fd=self.fd)
                raise failed
        return evicted

    def load(
        self,
        session_id: str,
        cookie_key: bytes,
        *,
        now: float | None = None,
    ) -> tuple[str, str, str, int, int] | None:
        if len(cookie_key) != 32:
            return None
        slot = _session_slot(session_id)
        name = f"{slot}.json"
        wall = time.time() if now is None else now
        with self.lock:
            fd = open_under(self.fd, (name,))
            if fd is None:
                return None
            try:
                with os.fdopen(fd, "rb") as handle:
                    raw = handle.read(MAX_SESSION_FILE + 1)
            except OSError:
                return None
            if len(raw) > MAX_SESSION_FILE:
                return None
            try:
                envelope = json.loads(raw)
            except ValueError:
                return None
            if not isinstance(envelope, dict) or envelope.get("v") != 1:
                return None
            login = envelope.get("login")
            stored_ip = envelope.get("client_ip")
            created_ns = envelope.get("created_ns")
            expires_at = envelope.get("expires_at")
            salt = _b64d(envelope.get("salt"))
            ciphertext = _b64d(envelope.get("ct"))
            tag = _b64d(envelope.get("tag"))
            if (
                not isinstance(login, str)
                or not isinstance(stored_ip, str)
                or isinstance(created_ns, bool)
                or not isinstance(created_ns, int)
                or isinstance(expires_at, bool)
                or not isinstance(expires_at, int)
                or salt is None
                or len(salt) != 16
                or ciphertext is None
                or not ciphertext
                or tag is None
                or len(tag) != 32
            ):
                return None
            if expires_at <= wall:
                return None  # keep the file: the clock may be wrong. The next save prunes it
        id_hash = _session_id_hash(session_id)
        enc_key, mac_key = _derive_session_keys(cookie_key, salt)
        aad = _session_aad(id_hash, login, stored_ip, created_ns, expires_at)
        expected_tag = hmac.new(mac_key, aad + b"\x00" + salt + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            return None
        plaintext = _xor_keystream(enc_key, ciphertext)
        try:
            secret_box = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(secret_box, dict):
            return None
        token = secret_box.get("token")
        csrf = secret_box.get("csrf")
        if not isinstance(token, str) or not isinstance(csrf, str) or not csrf:
            return None
        return login, token, csrf, created_ns, expires_at

    def delete(self, session_id: str) -> None:
        name = f"{_session_slot(session_id)}.json"
        with self.lock:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=self.fd)

    def clear(self) -> None:
        failed: OSError | None = None
        with self.lock:
            for name in os.listdir(self.fd):
                if not SESSION_FILE.fullmatch(name):
                    continue
                try:
                    os.unlink(name, dir_fd=self.fd)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    failed = exc
        if failed is not None:
            raise failed

    def _prune_locked(self, now: float, *, keep: set[str]) -> set[str]:
        evicted: set[str] = set()
        entries: list[tuple[int, str]] = []
        for name in os.listdir(self.fd):
            if not SESSION_FILE.fullmatch(name) or name[:-5] in keep:
                continue
            fd = open_under(self.fd, (name,))
            if fd is None:
                continue
            try:
                with os.fdopen(fd, "rb") as handle:
                    raw = handle.read(MAX_SESSION_FILE + 1)
            except OSError:
                continue
            try:
                data = json.loads(raw) if len(raw) <= MAX_SESSION_FILE else None
            except ValueError:
                data = None
            expires_at = data.get("expires_at") if isinstance(data, dict) else None
            created_ns = data.get("created_ns") if isinstance(data, dict) else None
            if (
                isinstance(expires_at, bool)
                or not isinstance(expires_at, int)
                or expires_at <= now
            ):
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=self.fd)
                evicted.add(name[:-5])
                continue
            valid_ns = isinstance(created_ns, int) and not isinstance(created_ns, bool)
            entries.append((created_ns if valid_ns else 0, name))
        limit = MAX_SESSIONS - 1
        if len(entries) > limit:
            entries.sort()
            for _, victim in entries[: len(entries) - limit]:
                with contextlib.suppress(OSError):
                    os.unlink(victim, dir_fd=self.fd)
                evicted.add(victim[:-5])
        return evicted

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class GitHubClient:
    """The few GitHub calls the actions need. Errors carry the HTTP status
    only, never a body, so nothing GitHub echoes back reaches a log."""

    def __init__(self, config: ActionsConfig):
        self.config = config

    def _call(self, method: str, url: str, *, token: str | None = None,
              form: dict[str, str] | None = None, payload: dict | None = None,
              shape: type = dict, allow_empty: bool = False, valid=lambda body: True):
        headers = {"Accept": "application/json", "User-Agent": "factory-dashboard"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if token is not None:
            if not token:  # a dropped token: see Actions._drop_token
                raise GitHubError(401)
            headers["Authorization"] = f"Bearer {token}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        status = 0
        try:
            with urllib.request.urlopen(request, timeout=GITHUB_TIMEOUT) as response:
                status = response.status
                raw = response.read(MAX_BYTES)
                if allow_empty and status == 204 and not raw:
                    return None
                body = json.loads(raw)
        except urllib.error.HTTPError as exc:
            raise GitHubError(exc.code) from None
        except (OSError, http.client.HTTPException, ValueError):
            raise GitHubError(status) from None
        if not isinstance(body, shape) or not valid(body):
            raise GitHubError(status)
        return body

    def device_code(self) -> dict:
        return self._call("POST", f"{self.config.web_base}/login/device/code",
                          form={"client_id": self.config.client_id, "scope": self.config.oauth_scope})

    def poll_token(self, device_code: str) -> dict:
        return self._call("POST", f"{self.config.web_base}/login/oauth/access_token", form={
            "client_id": self.config.client_id,
            "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        })

    def user(self, token: str) -> dict:
        return self._call("GET", f"{self.config.api_base}/user", token=token)

    def pull_head(self, token: str, repo: str, number: int) -> str:
        pull = self._call("GET", f"{self.config.api_base}/repos/{repo}/pulls/{number}", token=token,
                          valid=lambda pull: pull_sha(pull) is not None)
        return pull_sha(pull)

    def post_comment(self, token: str, repo: str, number: int, body: str) -> dict:
        return self._call("POST", f"{self.config.api_base}/repos/{repo}/issues/{number}/comments",
                          token=token, payload={"body": body},
                          valid=lambda comment: isinstance(comment.get("html_url"), str))

    def issue_comment(self, token: str, repo: str, comment_id: str) -> dict:
        return self._call("GET", f"{self.config.api_base}/repos/{repo}/issues/comments/{comment_id}",
                          token=token)

    def issue(self, token: str, repo: str, number: int) -> dict:
        return self._call("GET", f"{self.config.api_base}/repos/{repo}/issues/{number}", token=token)

    def repo_labels(self, token: str, repo: str, page: int) -> list:
        return self._call("GET", f"{self.config.api_base}/repos/{repo}/labels"
                          f"?per_page={LABEL_PAGE}&page={page}", token=token, shape=list)

    def add_label(self, token: str, repo: str, number: int, name: str) -> list:
        return self._call("POST", f"{self.config.api_base}/repos/{repo}/issues/{number}/labels",
                          token=token, payload={"labels": [name]}, shape=list)

    def remove_label(self, token: str, repo: str, number: int, name: str) -> list | None:
        encoded = urllib.parse.quote(name, safe="")
        return self._call(
            "DELETE", f"{self.config.api_base}/repos/{repo}/issues/{number}/labels/{encoded}",
            token=token, shape=list, allow_empty=True,
        )


TAILSCALED_UID = 0
TCP_ESTABLISHED = "01"


def tcp_socket_uid(
    peer: tuple[str, int], local: tuple[str, int], table: Path = Path("/proc/net/tcp")
) -> int | None:
    """Owner uid of the peer's end of the established IPv4 TCP connection
    peer <-> local, else None. A closed socket's timewait row is unowned and
    reports uid 0, so only an ESTABLISHED row counts."""
    def encode(ip: str, port: int) -> str:
        return f"{int.from_bytes(ipaddress.IPv4Address(ip).packed, sys.byteorder):08X}:{port:04X}"

    want = (encode(*peer), encode(*local))
    try:
        lines = table.read_text().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        cols = line.split()
        if len(cols) > 7 and (cols[1], cols[2], cols[3]) == (*want, TCP_ESTABLISHED):
            return int(cols[7])
    return None


def action_client(
    peer: tuple[str, int], local: tuple[str, int], forwarded_for: str, own_address: str | None
) -> str:
    """The last X-Forwarded-For hop when the peer is tailscaled on this node's
    TAILNET_IP or loopback, else the TCP peer."""
    hop = forwarded_for.rsplit(",", 1)[-1].strip()
    try:
        proxy = ipaddress.IPv4Address(peer[0])
        client = ipaddress.ip_address(hop)
    except ValueError:
        return peer[0]
    if client.version == 6:
        if client not in TAILNET6:
            return peer[0]
        hop = str(client)
    if peer[0] != own_address and not proxy.is_loopback:
        return peer[0]
    if tcp_socket_uid(peer, local) != TAILSCALED_UID:
        return peer[0]
    return hop


TAILSCALED_SOCKET = "/run/tailscale/tailscaled.sock"


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("local-tailscaled.sock", timeout=2)
        self.socket_path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def tailnet_ipv4(address: str, sock: str = TAILSCALED_SOCKET) -> str | None:
    """Tailnet IPv4 of the node holding tailnet IPv6 `address` (tailscaled
    whois), else None."""
    connection = _UnixHTTPConnection(sock)
    try:
        connection.request(
            "GET", f"/localapi/v0/whois?addr={urllib.parse.quote(address)}",
            headers={"Sec-Tailscale": "localapi"},
        )
        response = connection.getresponse()
        if response.status != 200:
            return None
        node = json.loads(response.read(MAX_WHOIS_BYTES)).get("Node") or {}
        prefixes = [ipaddress.ip_interface(item).ip for item in node.get("Addresses") or ()]
    except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError):
        return None
    finally:
        connection.close()
    if ipaddress.ip_address(address) not in prefixes:
        return None
    return next((str(ip) for ip in prefixes if ip.version == 4 and ip in TAILNET), None)


class Actions:
    """Sign-in flows and per-device sessions, shared by the server's
    request threads."""

    def __init__(self, config: ActionsConfig, store: SessionStore | None = None):
        self.config = config
        self.github = GitHubClient(config)
        self.store = store
        self.lock = threading.Lock()
        self.flows: dict[str, Flow] = {}
        self.sessions: dict[str, Session] = {}
        self.sign_out_alls = 0
        self.endings = 0  # goes up whenever a session may have ended before its time
        self.asks = AskReads()

    @property
    def session(self) -> Session | None:
        with self.lock:
            if not self.sessions:
                return None
            return next(reversed(self.sessions.values()))

    @session.setter
    def session(self, value: Session | None) -> None:
        with self.lock:
            self.sessions = {} if value is None else {value.session_id: value}

    def allows(self, peer: str) -> bool:
        try:
            return ipaddress.ip_address(peer) in self.config.clients
        except ValueError:
            return False

    def lookup_no_renew(self, raw_cookie: str | None, client_ip: str = "") -> Session | None:
        """The session a cookie opens, to choose, end or replace it: no
        renewal, no session file written and no cookie to send."""
        return self.current_with_renewal(raw_cookie, client_ip, renew=False)[0]

    def current_with_renewal(
        self, raw_cookie: str | None, client_ip: str = "", *, renew: bool = True
    ) -> tuple[Session | None, bool]:
        parsed = _parse_session_cookie(raw_cookie)
        if parsed is None or not self.allows(client_ip):
            return None, False
        session_id, cookie_key = parsed
        now_mono = time.monotonic()
        now_wall = time.time()
        renewed = False

        with self.lock:
            session = self.sessions.get(session_id)
            if session is not None and session.expires_at <= now_mono:
                self.sessions.pop(session_id, None)
                self._discard_stored(session_id)
                session = None
            if session is None and self.store is not None and cookie_key is not None:
                loaded = self.store.load(session_id, cookie_key, now=now_wall)
                if loaded is None:
                    return None, False
                login, token, csrf, created_ns, wall_expires_at = loaded
                if (
                    (token and OAUTH_APP_TOKEN.fullmatch(token) is None)
                    or login.casefold() != self.config.approver.casefold()
                    or is_bot_login(login)
                ):
                    self._discard_stored(session_id)
                    return None, False
                remaining = wall_expires_at - now_wall
                if remaining <= 0:
                    return None, False
                session = Session(
                    session_id,
                    login,
                    token,
                    csrf,
                    now_mono + remaining,
                    key_digest=hashlib.sha256(cookie_key).digest(),
                    created_ns=created_ns,
                    wall_expires_at=wall_expires_at,
                )
                self._prune_memory_locked(now_mono)
                while len(self.sessions) >= MAX_SESSIONS:
                    self.sessions.pop(next(iter(self.sessions)))
                self.sessions[session_id] = session

        if session is None:
            return None, False
        if session.key_digest is not None:
            if cookie_key is None or not hmac.compare_digest(
                hashlib.sha256(cookie_key).digest(), session.key_digest
            ):
                return None, False

        if not renew or self.store is None or cookie_key is None:
            return session, False
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None:
                return None, False
            if (
                session.wall_expires_at > 0
                and session.wall_expires_at - now_wall
                <= self.config.session_seconds
                - min(SESSION_RENEW_SECONDS, self.config.session_seconds // 2)
            ):
                new_wall_expires = int(now_wall) + self.config.session_seconds
                try:
                    self.store.save(
                        session.session_id,
                        cookie_key,
                        login=session.login,
                        token=session.token,
                        csrf=session.csrf,
                        created_ns=session.created_ns,
                        expires_at=new_wall_expires,
                        now=now_wall,
                    )
                except OSError:
                    sys.stderr.write("factory-dashboard-http: session store renew failed\n")
                else:
                    session = session._replace(
                        expires_at=now_mono + self.config.session_seconds,
                        wall_expires_at=new_wall_expires,
                    )
                    self.sessions[session_id] = session
                    renewed = True

        return session._replace(cookie_key=cookie_key), renewed

    def _discard_stored(self, session_id: str) -> None:
        if self.store is not None:
            with contextlib.suppress(OSError):
                self.store.delete(session_id)

    def _prune_memory_locked(self, now_mono: float) -> None:
        expired = [sid for sid, item in self.sessions.items() if item.expires_at <= now_mono]
        for sid in expired:
            self.sessions.pop(sid, None)

    def has_active_flow(self) -> bool:
        now = time.monotonic()
        with self.lock:
            return any(flow.expires_at > now for flow in self.flows.values())

    def start_flow(self) -> tuple[str, dict]:
        before = self.sign_out_alls
        try:
            grant = self.github.device_code()
        except GitHubError:
            raise ApiError(502, "github") from None
        fields = {key: grant.get(key) for key in ("device_code", "user_code", "verification_uri")}
        interval, expires_in = grant.get("interval", 5), grant.get("expires_in", 900)
        if not all(isinstance(value, str) and value for value in fields.values()) or not (
            isinstance(interval, int) and isinstance(expires_in, int)
        ):
            raise ApiError(502, "github")
        flow_id = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self.lock:
            if self.sign_out_alls != before:  # this sign-in was under way
                raise ApiError(409, "signed-out")
            self.flows = {key: flow for key, flow in self.flows.items() if flow.expires_at > now}
            while len(self.flows) >= MAX_FLOWS:
                self.flows.pop(next(iter(self.flows)))
            self.flows[flow_id] = Flow(str(fields["device_code"]), interval, now + expires_in)
        return flow_id, {
            "user_code": fields["user_code"],
            "verification_uri": fields["verification_uri"],
            "interval": interval,
            "expires_in": expires_in,
        }

    def known_flow(self, presented: list[str]) -> str | None:
        with self.lock:
            return next((flow_id for flow_id in presented if flow_id in self.flows), None)

    def poll_flow(
        self,
        flow_id: str | None,
        *,
        previous_cookies: Iterable[str] = (),
    ) -> tuple[str, Session | None, str | None]:
        now = time.monotonic()
        with self.lock:
            flow = self.flows.get(flow_id or "")
            if flow is None:
                raise ApiError(401, "no-flow")
            if flow.expires_at <= now:
                del self.flows[flow_id]
                return "expired", None, None
            if now < flow.next_poll:
                return "pending", None, None
            flow.next_poll = now + flow.interval
        try:
            answer = self.github.poll_token(flow.device_code)
        except GitHubError:
            raise ApiError(502, "github") from None
        token = answer.get("access_token")
        cookie_value: str | None = None
        if isinstance(token, str) and token:
            state, session, cookie_value = self._sign_in(
                token, flow_id=flow_id, previous_cookies=previous_cookies
            )
        else:
            state, session = DEVICE_ERRORS.get(str(answer.get("error")), "refused"), None
            if answer.get("error") == "slow_down":
                with self.lock:
                    flow.interval += 5
                    flow.next_poll = time.monotonic() + flow.interval
        if state != "pending":
            with self.lock:
                self.flows.pop(flow_id or "", None)
        return state, session, cookie_value

    def _sign_in(
        self,
        token: str,
        *,
        flow_id: str | None,
        previous_cookies: Iterable[str] = (),
    ) -> tuple[str, Session | None, str | None]:
        if OAUTH_APP_TOKEN.fullmatch(token) is None:
            return "refused", None, None
        try:
            user = self.github.user(token)
        except GitHubError:
            return "refused", None, None
        login = user.get("login")
        if (
            user.get("type") != "User"
            or not isinstance(login, str)
            or login.endswith("[bot]")
            or login.casefold() != self.config.approver.casefold()
        ):
            return "refused", None, None
        session_id = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now_mono = time.monotonic()
        now_wall = time.time()
        created_ns = time.time_ns()
        wall_expires_at = int(now_wall) + self.config.session_seconds
        cookie_key: bytes | None = None
        key_digest: bytes | None = None
        cookie_value = session_id
        evicted_slots: set[str] = set()
        replaces = {prev[0] for prev in map(_parse_session_cookie, previous_cookies) if prev is not None}
        if self.store is not None:
            cookie_key = secrets.token_bytes(32)
            key_digest = hashlib.sha256(cookie_key).digest()
            cookie_value = f"{session_id}.{_b64e(cookie_key)}"
        session = Session(
            session_id,
            login,
            token,
            csrf,
            now_mono + self.config.session_seconds,
            key_digest=key_digest,
            created_ns=created_ns,
            wall_expires_at=wall_expires_at,
        )
        with self.lock:
            # Over the file changes too: sign_out(all_sessions=True) runs wholly before or
            # wholly after this, and a renewal must not write a replaced session back.
            if flow_id not in self.flows:
                return "expired", None, None
            self.endings += 1
            for sid in replaces:  # one whose file cannot be removed is read from it again
                self.sessions.pop(sid, None)
            if self.store is not None and cookie_key is not None:
                try:
                    evicted_slots = self.store.save(
                        session_id,
                        cookie_key,
                        login=login,
                        token=token,
                        csrf=csrf,
                        created_ns=created_ns,
                        expires_at=wall_expires_at,
                        now=now_wall,
                        replaces=replaces,
                    )
                except OSError:
                    raise ApiError(500, "session-store") from None
            if evicted_slots:
                for sid in [k for k in self.sessions if _session_slot(k) in evicted_slots]:
                    self.sessions.pop(sid, None)
            self._prune_memory_locked(now_mono)
            while len(self.sessions) >= MAX_SESSIONS:
                self.sessions.pop(next(iter(self.sessions)))
            self.sessions[session_id] = session
        return "signed-in", session, cookie_value

    def sign_out(self, session_id: str | None = None, *, all_sessions: bool = False) -> None:
        with self.lock:
            self.endings += 1
            try:
                if all_sessions or session_id is None:
                    self.sessions.clear()
                    self.flows.clear()
                    self.sign_out_alls += 1
                    if self.store is not None:
                        self.store.clear()
                else:
                    self.sessions.pop(session_id, None)
                    if self.store is not None:
                        self.store.delete(session_id)
            except OSError:
                raise ApiError(500, "session-store") from None

    def _github_failure(self, session: Session, exc: GitHubError, *, unsent: bool = False) -> ApiError:
        """unsent: GitHub failed at a read, before anything was sent for it to write."""
        failure = github_failure(exc)
        if unsent:
            failure.body["sent"] = False
        if exc.status == 401 and not self._drop_token(session):
            failure.body["retry"] = True
        return failure

    def _drop_token(self, session: Session) -> bool:
        """After a GitHub 401: ask GitHub once more, since one 401 can be a
        passing fault, and forget a token it refuses again. The dashboard
        session stays. Only what needs GitHub waits for a new sign-in."""
        try:
            self.github.user(session.token)
            return False
        except GitHubError as exc:
            if exc.status != 401:
                return False
        with self.lock:
            held = self.sessions.get(session.session_id)
            if held is not None:
                if held.token not in ("", session.token):
                    return False
                self.sessions[session.session_id] = held._replace(token="")
            self._drop_stored_token(session)
        return True

    def _drop_stored_token(self, session: Session) -> None:
        """Seal the stored session again without its refused token. No file
        means it was signed out, and it stays so. Runs under self.lock."""
        if self.store is None or session.cookie_key is None:
            return
        stored = self.store.load(session.session_id, session.cookie_key)
        if stored is None or not stored[1] or session.token not in ("", stored[1]):
            return
        login, _, csrf, created_ns, expires_at = stored
        try:
            self.store.save(
                session.session_id, session.cookie_key, login=login, token="", csrf=csrf,
                created_ns=created_ns, expires_at=expires_at,
            )
        except OSError:
            sys.stderr.write("factory-dashboard-http: session store token drop failed\n")

    def post_as_approver(self, session: Session, target: Target, body: str) -> str:
        try:
            comment = self.github.post_comment(session.token, target.repo, target.number, body)
        except GitHubError as exc:
            raise self._github_failure(session, exc) from None
        author = comment.get("user")
        login = author.get("login") if isinstance(author, dict) else None
        url = comment.get("html_url")
        if (
            not isinstance(login, str)
            or login.casefold() != self.config.approver.casefold()
            or comment.get("performed_via_github_app") is not None
        ):
            self.sign_out(session.session_id)
            raise ApiError(502, "wrong-author")
        return url

    def head(self, session: Session, target: Target) -> str:
        try:
            return self.github.pull_head(session.token, target.repo, target.number)
        except GitHubError as exc:
            raise self._github_failure(session, exc, unsent=True) from None

    def comment(self, session: Session, repo: str, comment_id: str) -> dict:
        try:
            return self.github.issue_comment(session.token, repo, comment_id)
        except GitHubError as exc:
            raise self._github_failure(session, exc) from None

    def _checked_issue(self, session: Session, plan: LabelPlan) -> dict:
        issue = self.github.issue(session.token, plan.repo, plan.number)
        is_pull = "pull_request" in issue
        if plan.kind == "issue" and is_pull:
            raise ApiError(409, "pull-request")
        if plan.kind == "pull" and not is_pull:
            raise ApiError(409, "not-pull-request")
        if issue.get("state") != "open":
            raise ApiError(409, "closed")
        return issue

    def apply_label(self, session: Session, plan: LabelPlan) -> str:
        unsent = True
        try:
            issue = self._checked_issue(session, plan)
            present = label_named(label_names(issue.get("labels")), plan.digest, exact=plan.exact)
            if plan.add:
                if present is not None:
                    return "already"
                name = self._repo_label(session, plan.repo, plan.digest, exact=plan.exact)
                unsent = False
                after = self.github.add_label(session.token, plan.repo, plan.number, name)
                if name not in label_names(after):
                    raise ApiError(502, "github")
                return "labelled"
            if present is None:
                return "already"
            unsent = False
            try:
                after = self.github.remove_label(session.token, plan.repo, plan.number, present)
            except GitHubError as exc:
                if exc.status == 404:
                    return "already"
                raise
            if after is not None and label_named(label_names(after), plan.digest, exact=plan.exact) is not None:
                raise ApiError(502, "github")
            return "removed"
        except GitHubError as exc:
            raise self._github_failure(session, exc, unsent=unsent) from None

    def label_state(self, session: Session, plan: LabelPlan) -> bool:
        try:
            issue = self._checked_issue(session, plan)
        except GitHubError as exc:
            raise self._github_failure(session, exc, unsent=True) from None
        return label_named(label_names(issue.get("labels")), plan.digest, exact=plan.exact) is not None

    def _repo_label(self, session: Session, repo: str, digest: str, *, exact: bool = True) -> str:
        for page in itertools.count(1):
            labels = self.github.repo_labels(session.token, repo, page)
            name = label_named(label_names(labels), digest, exact=exact)
            if name is not None:
                return name
            if len(labels) < LABEL_PAGE:
                break
        raise ApiError(409, "no-such-label")


def short_digest(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def label_named(names: set[str], digest: str, *, exact: bool = True) -> str | None:
    return next(
        (name for name in names if short_digest(name if exact else name.casefold()) == digest),
        None,
    )


def label_names(labels: object) -> set[str]:
    return {
        item["name"] for item in labels if isinstance(item, dict) and isinstance(item.get("name"), str)
    } if isinstance(labels, list) else set()


def _number(value: object) -> int:
    if isinstance(value, bool):
        raise ApiError(400, "bad-number")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,9}", value):
        return int(value)
    raise ApiError(400, "bad-number")


def parse_target(payload: dict, kind: str, key: str) -> Target:
    repo = payload.get("repo")
    if not isinstance(repo, str) or REPO.fullmatch(repo) is None:
        raise ApiError(400, "bad-repo")
    if kind not in ("issue", "pull"):
        raise ApiError(400, "bad-kind")
    return Target(repo, _number(payload.get(key)), kind)


def read_status(source: DirSource | DirectSource) -> dict:
    try:
        status = json.loads(source.read("status.json") or b"null")
    except SnapshotUnavailable:
        raise ApiError(503, "snapshot-unavailable") from None
    except ValueError:
        return {}
    return status if isinstance(status, dict) else {}


def snapshot_row(source: DirSource | DirectSource, target: Target) -> dict:
    """The status.json ticket row that names `target`. The snapshot is the
    allowlist, so the server never acts on a ticket the dashboard does not show."""
    tickets = read_status(source).get("tickets")
    for row in tickets if isinstance(tickets, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("repo"), str):
            continue
        if row["repo"].casefold() != target.repo.casefold():
            continue
        if target.kind == "issue" and row.get("source") == f"#{target.number}":
            return row
        if target.kind == "pull" and row.get("pr") == str(target.number):
            return row
    raise ApiError(404, "not-in-snapshot")


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_slot_max(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 64


FIELDS = {"enabled": _is_bool, "drain": _is_bool, "slot_max": _is_slot_max}


def _is_devices(value: object) -> bool:
    return (isinstance(value, list) and all(isinstance(item, str) for item in value)
            and len(set(value)) == len(value))


def _is_max_jobs_expect(value: object) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


ACCOUNT_ID = re.compile(r"^(?!\.\.?$)[A-Za-z0-9._-]{1,64}$")
ACCOUNT_HARNESSES = ("claude", "codex", "cursor", "gemini", "external")
DEFAULT_ACCOUNT_IDS = frozenset(
    f"{harness}-default" for harness in ACCOUNT_HARNESSES if harness != "external"
)
ACCOUNT_REQUEST_KEYS = frozenset({"id", "actor", "requested_at", "target", "op", "account"})
ACCOUNT_ADD_OPTIONAL_KEYS = frozenset({"auth_mode", "endpoint", "endpoint_scope", "placement", "shard_count"})
ACCOUNT_AUTH_MODES = ("oauth", "api_key", "endpoint")
ACCOUNT_ENDPOINT_SCOPES = ("local", "tailnet")
ACCOUNT_PLACEMENT_MODES = ("explicit", "all", "shard")
ACCOUNT_OPS = {
    "add": frozenset({"harness", "max_jobs", "signed_in_on"}),
    "set": frozenset({"field", "expect", "value"}),
    "remove": frozenset({"expect"}),
    "prepare": frozenset({"device"}),
    "doctor": frozenset({"device"}),
    "signout": frozenset({"device"}),
    "reset-auth": frozenset({"device"}),
    "smoke-probe": frozenset({"device"}),
    "refresh-gh": frozenset({"device"}),
}
ACCOUNT_FIELDS = {
    "max_jobs": (_is_slot_max, _is_max_jobs_expect),
    "paused": (_is_bool, _is_bool),
    "signed_in_on": (_is_devices, _is_devices),
}
REMOVE_EXPECT_KEYS = frozenset({"harness", "max_jobs", "paused", "signed_in_on"})


def _is_account_view(value: object) -> bool:
    return (isinstance(value, dict) and set(value) == REMOVE_EXPECT_KEYS
            and value["harness"] in ACCOUNT_HARNESSES
            and all(expect_ok(value[key]) for key, (_, expect_ok) in ACCOUNT_FIELDS.items()))


def _is_endpoint_url(value: object) -> bool:
    if not isinstance(value, str) or not (0 < len(value) <= 256):
        return False
    if any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in value):
        return False
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and not parts.fragment
    )


def _is_add_shape(p: dict) -> bool:
    if not (p["harness"] in ACCOUNT_HARNESSES and _is_slot_max(p["max_jobs"]) and _is_devices(p["signed_in_on"])):
        return False
    auth_mode = p.get("auth_mode", "oauth")
    if not isinstance(auth_mode, str) or auth_mode not in ACCOUNT_AUTH_MODES:
        return False
    endpoint = p.get("endpoint")
    if auth_mode == "endpoint":
        if not _is_endpoint_url(endpoint):
            return False
    elif endpoint is not None:
        return False
    scope = p.get("endpoint_scope")
    if scope is not None and (auth_mode != "endpoint" or scope not in ACCOUNT_ENDPOINT_SCOPES):
        return False
    placement = p.get("placement", "explicit")
    if not isinstance(placement, str) or placement not in ACCOUNT_PLACEMENT_MODES:
        return False
    shard_count = p.get("shard_count")
    if placement == "shard":
        if not _is_slot_max(shard_count):
            return False
    elif shard_count is not None:
        return False
    return True


ACCOUNT_SHAPES: dict[str, Callable[[dict], bool]] = {
    "add": _is_add_shape,
    "set": lambda p: (ACCOUNT_FIELDS[p["field"]][0](p["value"])
                      and ACCOUNT_FIELDS[p["field"]][1](p["expect"])),
    "remove": lambda p: _is_account_view(p["expect"]),
    "prepare": lambda p: isinstance(p["device"], str),
    "doctor": lambda p: isinstance(p["device"], str),
    "signout": lambda p: isinstance(p["device"], str),
    "reset-auth": lambda p: isinstance(p["device"], str),
    "smoke-probe": lambda p: isinstance(p["device"], str),
    "refresh-gh": lambda p: isinstance(p["device"], str),
}
ACCOUNT_DEVICES: dict[str, Callable[[dict], list]] = {
    "add": lambda p: p["signed_in_on"],
    "set": lambda p: p["value"] if p["field"] == "signed_in_on" else [],
    "remove": lambda p: [],
    "prepare": lambda p: [p["device"]],
    "doctor": lambda p: [p["device"]],
    "signout": lambda p: [p["device"]],
    "reset-auth": lambda p: [p["device"]],
    "smoke-probe": lambda p: [p["device"]],
    "refresh-gh": lambda p: [p["device"]],
}

OWNER_OPS = ("pass", "take", "fault")
OWNER_FAULT_KINDS = ("unreachable", "down", "old-code", "ci-pool")
OWNER_DEVICE_FAULT_KINDS = ("unreachable",)
OWNER_FAULT_DEVICE = re.compile(
    r"^(?:[a-z0-9][a-z0-9-]{0,62}|\[redacted\]|"
    r"(?:[a-z0-9][a-z0-9-]{0,46}-|\[redacted\])?\[redacted-token\])$"
)
WAIT_SUBJECT = "wait"
FLAG_PREFIX = "flag:"
OWNER_ITEM_KEYS = frozenset({"repo", "ticket_id", "subject", "expect"})
OWNER_WAIT_EXPECT_KEYS = frozenset({"state", "why", "comment_id"})
OWNER_NOTE_LIMIT = 500

ROUTING_OPS = ("save", "reset", "add-model", "remove-model")
ROUTING_ROLES = ("build", "review", "plan", "orchestrate", "qa")
ROUTING_DIFFICULTIES = ("hard", "any", "easy")
ROUTING_OP_KEYS = {
    "save": frozenset({"target", "op", "expect", "value"}),
    "reset": frozenset({"target", "op", "expect"}),
    "add-model": frozenset({"target", "op", "harness", "model"}),
    "remove-model": frozenset({"target", "op", "harness", "model"}),
}
ROUTING_MIX_KEYS = frozenset({"pools", "name"})
ROUTING_POOL_ROLES = ("build", "review", "plan", "orchestrate", "qa")
ROUTING_EFFORTS = ("max", "xhigh", "high", "medium", "low")
ROUTING_MODEL_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
ROUTING_HARNESS = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ROUTING_KNOWN_HARNESSES = ("claude", "codex", "cursor", "gemini")
ROUTING_FAMILY_PATTERNS = (
    (re.compile(r"^(?:claude|sonnet|opus|haiku|fable)(?=$|[-._:0-9])"), "anthropic"),
    (re.compile(r"^(?:gpt|codex)(?=$|[-._:0-9])"), "openai"),
    (re.compile(r"^o[0-9]+(?=$|[-._:])"), "openai"),
    (re.compile(r"^gemini(?=$|[-._:0-9])"), "google"),
    (re.compile(r"^grok(?=$|[-._:0-9])"), "xai"),
)
ROUTING_OTHER_MODEL_LINES = ("opus-mt", "gpt-j", "gpt-neo")
ROUTING_HARNESS_FAMILIES = {"claude": "anthropic", "codex": "openai", "gemini": "google"}
VENUE_OPS = ("save", "reset", "ticket-override")
VENUE_ROLES = ("plan", "build", "fix", "review", "qa")
VENUE_POLICIES = (
    "cloud-first-local-fallback",
    "local-first-cloud-overflow",
    "cloud-only",
    "local-only",
)
VENUE_OVERRIDES = ("auto", "local", "cloud")
VENUE_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
VENUE_TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VENUE_OP_KEYS = {
    "save": frozenset({"target", "op", "expect", "value"}),
    "reset": frozenset({"target", "op", "expect"}),
    "ticket-override": frozenset({"target", "op", "repo", "ticket_id", "override"}),
}
MAX_VENUE_REPOS = 64
RESTART_COMPONENT = re.compile(
    r"waiters|poller|linear-webhook|signin-broker|qa-worker|cloud-dev-worker|waiter:[a-z0-9-]{1,39}")
MAX_ROUTING_HARNESSES = 8


def _is_routing_version(value: object) -> bool:
    return value is None or type(value) is int


def _venue_roles_fault(raw: object) -> str | None:
    if not isinstance(raw, dict):
        return "bad-shape"
    for role, share in raw.items():
        if not isinstance(role, str) or role not in VENUE_ROLES:
            return "unknown-role"
        if role == "fix" and share is None:
            continue
        if not _is_share(share):
            return "bad-share"
    return None


def _venue_value_fault(value: object) -> str | None:
    if not isinstance(value, dict) or not value:
        return "bad-shape"
    allowed = {"policy", "roles", "repos", "name"}
    if not set(value) <= allowed:
        return "bad-shape"
    if "policy" in value and (
        not isinstance(value["policy"], str) or value["policy"] not in VENUE_POLICIES
    ):
        return "unknown-policy"
    if "roles" in value and (fault := _venue_roles_fault(value["roles"])) is not None:
        return fault
    if "name" in value and value["name"] is not None:
        name = value["name"]
        if not isinstance(name, str) or len(name) > 120 or any(category(c) == "Cc" for c in name):
            return "bad-name"
    if "repos" in value:
        repos = value["repos"]
        if not isinstance(repos, dict) or len(repos) > MAX_VENUE_REPOS:
            return "bad-shape"
        seen: set[str] = set()
        for repo, cfg in repos.items():
            if not isinstance(repo, str) or ".." in repo or VENUE_REPO_RE.fullmatch(repo) is None:
                return "bad-repo"
            key = repo.lower()
            if key in seen:
                return "bad-repo"
            seen.add(key)
            if not isinstance(cfg, dict) or not set(cfg) <= {"policy", "roles"}:
                return "bad-shape"
            if "policy" in cfg and cfg["policy"] is not None and (
                not isinstance(cfg["policy"], str) or cfg["policy"] not in VENUE_POLICIES
            ):
                return "unknown-policy"
            if "roles" in cfg and (fault := _venue_roles_fault(cfg["roles"])) is not None:
                return fault
    return None


def _is_share(value: object) -> bool:
    return type(value) is int and 0 <= value <= 100


def _is_routing_block(block: object) -> bool:
    return (isinstance(block, dict) and "difficulty" in block
            and set(block) <= {"difficulty", *ROUTING_ROLES}
            and isinstance(block["difficulty"], str)
            and block["difficulty"] in ROUTING_DIFFICULTIES
            and all(_is_share(block[role]) for role in ROUTING_ROLES if role in block))


def _is_routing_shape(value: object) -> bool:
    return (isinstance(value, dict) and len(value) <= MAX_ROUTING_HARNESSES
            and all(isinstance(name, str) and ROUTING_HARNESS.fullmatch(name)
                    and _is_routing_block(block) for name, block in value.items()))


def _routing_model_family_fault(harness: object, model: str) -> str | None:
    if not isinstance(harness, str) or harness not in ROUTING_KNOWN_HARNESSES:
        return None
    lowered = model.lower()
    hint = None
    if not lowered.startswith(ROUTING_OTHER_MODEL_LINES):
        hint = next((family for pattern, family in ROUTING_FAMILY_PATTERNS if pattern.match(lowered)), None)
    family = ROUTING_HARNESS_FAMILIES.get(harness, hint)
    if family is None or (hint is not None and family != hint):
        return "model-family-mismatch"
    return None


def _routing_mix_fault(payload: dict) -> str | None:
    pools = payload.get("pools", {})
    if not isinstance(pools, dict):
        return "bad-shape"
    if any(role not in ROUTING_POOL_ROLES for role in pools):
        return "unknown-role"
    name = payload.get("name")
    if "name" in payload and (
        not isinstance(name, str) or len(name) > 120 or any(category(c) == "Cc" for c in name)
    ):
        return "bad-name"
    for pool in pools.values():
        if not isinstance(pool, list):
            return "bad-shape"
        if not pool:
            return "empty-pool"
        seen = set()
        for candidate in pool:
            if not isinstance(candidate, dict) or set(candidate) != {"harness", "model", "effort"}:
                return "bad-shape"
            harness, model, effort = candidate["harness"], candidate["model"], candidate["effort"]
            if not isinstance(harness, str):
                return "bad-shape"
            if not isinstance(model, str) or ROUTING_MODEL_TOKEN.fullmatch(model) is None:
                return "bad-model"
            if (fault := _routing_model_family_fault(harness, model)) is not None:
                return fault
            if not isinstance(effort, str) or effort not in ROUTING_EFFORTS:
                return "bad-effort"
            if harness in seen:
                return "duplicate-harness"
            seen.add(harness)
    return None


def is_bot_login(login: str) -> bool:
    return login.endswith("[bot]") or BOT_USER.fullmatch(login.casefold()) is not None


def is_approver(actions: Actions, session: Session) -> bool:
    return session.login.casefold() == actions.config.approver.casefold() and not is_bot_login(
        session.login
    )


def require_approver(actions: Actions, session: Session) -> None:
    if not is_approver(actions, session):
        raise ApiError(403, "not-approver")


def device_row(status: dict, device: object) -> dict:
    """The status.json `slots.devices[]` row named `device`: only devices the
    dashboard shows can be changed."""
    slots = status.get("slots")
    devices = slots.get("devices") if isinstance(slots, dict) else None
    for row in devices if isinstance(devices, list) else []:
        if isinstance(row, dict) and isinstance(device, str) and row.get("name") == device:
            return row
    raise ApiError(404, "not-in-snapshot")


def account_row(status: dict, account: str) -> dict | None:
    accounts = status.get("accounts")
    for row in accounts if isinstance(accounts, list) else []:
        if isinstance(row, dict) and row.get("id") == account:
            return row
    return None


def account_view(row: dict) -> dict:
    signed_in = row.get("signed_in_on")
    return {
        "harness": row.get("harness"),
        "max_jobs": row.get("max_jobs"),
        "paused": row.get("paused"),
        "signed_in_on": frozenset(
            entry["device"] for entry in (signed_in if isinstance(signed_in, list) else [])
            if isinstance(entry, dict) and isinstance(entry.get("device"), str)
        ),
    }


def applied_ids(status: dict) -> set[str]:
    settings = status.get("settings")
    results = settings.get("results") if isinstance(settings, dict) else None
    return {
        entry["id"] for entry in (results if isinstance(results, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }


EASTERN = ZoneInfo("America/New_York")
MAX_WORDS = MAX_COMMENT // 2
COMMENT_ID = re.compile(r"[0-9]{1,20}")
WAIT_COMMENT_ID = re.compile(r"[0-9]{1,20}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ISSUE_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
AUDIT_FIELDS = ("repo", "ticket_id", "action", "expect_state", "head")
GO_HEADER = "<!-- orch:v1 kind=go from=approver role=approver state=building -->"
ANSWERS_HEADER = "<!-- orch:v1 kind=answers from=approver role=approver -->"
CLOSE_HEADER = "<!-- orch:v1 kind=answers from=approver role=approver state=abandoned -->"
RETRY_HEADER = "<!-- orch:v1 kind=retry from=approver role=approver -->"
HANDOFF_HEADER = "<!-- orch:v1 kind=answers from=approver role=approver state=handed-off -->"
DEFAULT_WORDS = "**Default wording**"


def clock() -> datetime:
    return datetime.now(EASTERN)


def _quoted_block(label: str, text: str, at: datetime) -> str:
    """Each line quoted and any HTML comment marker escaped, so nothing Max
    types can be a comment's first line or close a header."""
    at = at.astimezone(EASTERN)
    stamp = f"{at:%Y-%m-%d} {at.hour % 12 or 12}:{at:%M %p} ET"
    quoted = []
    for line in text.strip().splitlines():
        line = line.rstrip().replace("<!--", "&lt;!--").replace("-->", "--&gt;")
        quoted.append(f"> {line}" if line else ">")
    return f"{label} (Max {stamp})\n" + "\n".join(quoted) + "\n"


def words_block(words: str, at: datetime) -> str:
    return _quoted_block("**Max's words**", words, at)


def default_block(text: str, at: datetime) -> str:
    return _quoted_block(DEFAULT_WORDS, text, at)


class ActFacts(NamedTuple):
    repo: str
    ticket_id: str
    number: int | None
    head: str | None
    comment_id: str | None
    words: str
    why: str | None = None


class ActOutcome(NamedTuple):
    result: Literal["posted", "spooled"]
    status: int
    body: dict
    key: tuple[str, str]


def _act_body(spec: ActionSpec, row: dict, wait: dict, words: str, head: str | None, number: int | None) -> str:
    cid = wait.get("comment_id")
    return spec.body(ActFacts(
        row["repo"], row["ticket_id"], number, head,
        cid if isinstance(cid, str) and WAIT_COMMENT_ID.fullmatch(cid) else None,
        words_block(words, clock()) if words.strip() else default_block(spec.default, clock()),
        why if isinstance(why := wait.get("why"), str) else None,
    ))


def _option_body(header: str, option: str) -> Callable[[ActFacts], str]:
    return lambda facts: f"{header}\n\n**Option**\n{option}\n\n{facts.words}"


def _github_comment_url(facts: ActFacts) -> str | None:
    if facts.number is None or facts.comment_id is None or COMMENT_ID.fullmatch(facts.comment_id) is None:
        return None
    return f"{GITHUB_WEB}/{facts.repo}/issues/{facts.number}#issuecomment-{facts.comment_id}"


def _change_criterion_body(facts: ActFacts) -> str:
    return (
        f"{ANSWERS_HEADER}\n\n**Option**\nChange the criterion\n\n"
        f"**Stop**\n{_github_comment_url(facts) or facts.comment_id}\n\n"
        f"{facts.words}"
    )


def _split_body(facts: ActFacts) -> str:
    url = _github_comment_url(facts)
    link = f": {url}" if url else "."
    return f"{CLOSE_HEADER}\n\nSplit per the plan's Proposed split{link}\n\n{facts.words}"


def _another_round_body(facts: ActFacts) -> str:
    option = "Fix round" if facts.why == "unsat" else "Another round"
    return (
        f"{GO_HEADER}\n\n**Option**\n{option}\n\n**Ticket**\n{facts.repo}#{facts.ticket_id}\n\n{facts.words}\n"
        "**Instruction**\nRun one more round, as the words above say.\n"
    )


def _request_changes_body(facts: ActFacts) -> str:
    return (
        f"{GO_HEADER}\n\n**Visual QA changes requested** (head `{facts.head}`)\n\n"
        f"{facts.words}"
    )


def _rerun_qa_body(facts: ActFacts) -> str:
    return (
        f"{RETRY_HEADER}\n\n**Re-run QA** (head `{facts.head}`)\n\n"
        f"{facts.words}"
    )


def _waive_qa_body(facts: ActFacts) -> str:
    return f"/qa waive {facts.head}\n\n{facts.words}"


class ActionSpec(NamedTuple):
    head_bound: bool
    body: Callable[[ActFacts], str]
    default: str | None
    option: str | None = None
    stop_bound: bool = False


# Mirrors lib/max_actions.py ACTIONS; tests/test_max_actions.py checks they match.
ACTIONS: dict[str, ActionSpec] = {
    "ok": ActionSpec(
        True, lambda facts: f"<!-- orch:v1 kind=ok head={facts.head} -->\n\n{facts.words}", "Merge OK."
    ),
    "request-changes": ActionSpec(True, _request_changes_body, None),
    "rerun-qa": ActionSpec(True, _rerun_qa_body, "Re-run QA."),
    "approve-plan": ActionSpec(False, lambda facts: f"{GO_HEADER}\n\n{facts.words}", "Approve the plan as-is."),
    "split": ActionSpec(False, _split_body, "Split as the plan proposes."),
    "change-criterion": ActionSpec(False, _change_criterion_body, None, "Change the criterion", stop_bound=True),
    "another-round": ActionSpec(False, _another_round_body, "Run one more round."),
    "overrule": ActionSpec(
        False, _option_body(GO_HEADER, "Overrule the finding"), "Overrule the finding.", "Overrule the finding"
    ),
    "split-stop": ActionSpec(False, _option_body(CLOSE_HEADER, "Split"), "Split.", "Split"),
    "answer": ActionSpec(False, lambda facts: f"{ANSWERS_HEADER}\n\n{facts.words}", None),
    "retry": ActionSpec(False, lambda facts: f"{RETRY_HEADER}\n\n{facts.words}", "Requeue the job."),
    "resume": ActionSpec(False, lambda facts: f"{GO_HEADER}\n\n{facts.words}", "Resume."),
    "waive-qa": ActionSpec(True, _waive_qa_body, "Waive QA."),
    "close": ActionSpec(False, lambda facts: f"{CLOSE_HEADER}\n\n{facts.words}", "Close."),
    "hand-off": ActionSpec(False, lambda facts: f"{HANDOFF_HEADER}\n\n{facts.words}", "Hand off."),
}


def ticket_row(status: dict, repo: object, ticket_id: object) -> dict:
    tickets = status.get("tickets")
    if isinstance(repo, str) and isinstance(ticket_id, str):
        for row in tickets if isinstance(tickets, list) else []:
            if (
                isinstance(row, dict)
                and isinstance(row.get("repo"), str)
                and row["repo"].casefold() == repo.casefold()
                and row.get("ticket_id") == ticket_id
            ):
                return row
    raise ApiError(404, "not-in-snapshot")


def _is_utf8_string(value: object) -> bool:
    return isinstance(value, str) and re.search(r"[\ud800-\udfff]", value) is None


def _flag_expect_reason(expect: object) -> str | None:
    if expect is None or expect == {}:
        return None
    if isinstance(expect, dict):
        if expect.keys() == {"reason"} and _is_utf8_string(expect["reason"]):
            return expect["reason"]
        if (expect.keys() == OWNER_WAIT_EXPECT_KEYS and expect["state"] is None
                and expect["comment_id"] is None and _is_utf8_string(expect["why"])):
            return expect["why"]
    raise ApiError(400, "bad-value")


def owner_fault(status: dict, payload: dict) -> dict:
    fault, device = payload["fault"], payload.get("device")
    if fault not in OWNER_FAULT_KINDS or not (
        _fullmatch(OWNER_FAULT_DEVICE, device) if fault in OWNER_DEVICE_FAULT_KINDS else device is None
    ):
        raise ApiError(400, "bad-value")
    rows = status.get("machine_faults")
    for row in rows if isinstance(rows, list) else []:
        if (isinstance(row, dict) and row.get("kind") == fault
                and "device" in row and row["device"] == device
                and _is_utf8_string(row.get("title")) and row["title"]):
            return {"fault": fault, "device": device, "text": row["title"]}
    raise ApiError(409, "changed")


def owner_item(status: dict, item: object, required_owner: str) -> dict:
    if not isinstance(item, dict) or item.keys() != OWNER_ITEM_KEYS:
        raise ApiError(400, "bad-keys")
    repo, ticket_id = item["repo"], item["ticket_id"]
    subject, expect = item["subject"], item["expect"]
    if not (isinstance(repo, str) and _is_utf8_string(subject)
            and (REPO.fullmatch(repo) or (subject.startswith(FLAG_PREFIX) and repo.lower() == "orch"))
            and _is_utf8_string(ticket_id) and 1 <= len(ticket_id) <= 64):
        raise ApiError(400, "bad-value")
    if subject == WAIT_SUBJECT:
        if not (isinstance(expect, dict) and expect.keys() == OWNER_WAIT_EXPECT_KEYS
                and _is_utf8_string(expect["state"]) and _is_utf8_string(expect["why"])
                and (expect["comment_id"] is None or _is_utf8_string(expect["comment_id"]))):
            raise ApiError(400, "bad-value")
        row = ticket_row(status, repo, ticket_id)
        wait = row.get("wait")
        if not isinstance(wait, dict) or expect != {
            "state": row.get("state"), "why": wait.get("why"), "comment_id": wait.get("comment_id"),
        }:
            raise ApiError(409, "changed")
        current_owner = "approver"
    else:
        reason = subject.removeprefix(FLAG_PREFIX)
        if not subject.startswith(FLAG_PREFIX) or not 1 <= len(reason) <= 64:
            raise ApiError(400, "bad-value")
        expected_reason = _flag_expect_reason(expect)
        inbox = status.get("driver_inbox")
        for row in inbox if isinstance(inbox, list) else []:
            if (isinstance(row, dict) and isinstance(row.get("repo"), str)
                    and row["repo"].casefold() == repo.casefold() and row.get("ticket_id") == ticket_id
                    and row.get("reason") == reason):
                break
        else:
            raise ApiError(404, "not-in-snapshot")
        if expected_reason is not None and expected_reason != reason:
            raise ApiError(409, "changed")
        current_owner = "driver"
    owner = row.get("owner")
    if owner is not None:
        current_owner = owner.get("who") if isinstance(owner, dict) else None
    if current_owner != required_owner:
        raise ApiError(409, "changed")
    return {**item, "repo": row["repo"]}


LABEL_REF = re.compile(rf"({REPO.pattern})#({ISSUE_NUMBER.pattern})")
LINEAR_KEY = re.compile(r"[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}")
SHORT_HASH = re.compile(r"[0-9a-f]{16}")
LABEL_PAGE = 100
URGENT_LABEL = "urgent"
FEEDER_WAITING = frozenset({"waiting-blocked", "waiting-capacity"})


def project_row(status: dict, repo: str) -> dict | None:
    projects = status.get("projects")
    for row in projects if isinstance(projects, list) else []:
        if (
            isinstance(row, dict)
            and isinstance(row.get("repo"), str)
            and REPO.fullmatch(row["repo"])
            and row["repo"].casefold() == repo.casefold()
        ):
            return row
    return None


def open_blocker(status: dict, repo: str, number: int) -> bool:
    """Whether a waiting feeder item names repo#number as a blocker the feeder
    read as open, which `_blocked_by` writes as a ticket with no note."""
    feeder = status.get("feeder")
    items = feeder.get("items") if isinstance(feeder, dict) else None
    wanted = f"{repo}#{number}".casefold()
    return any(
        isinstance(entry, dict) and entry.get("kind") == "ticket" and entry.get("note") is None
        and isinstance(entry.get("ref"), str) and entry["ref"].casefold() == wanted
        for item in (items if isinstance(items, list) else []) if isinstance(item, dict)
        for entry in (item.get("blocked_by") if isinstance(item.get("blocked_by"), list) else [])
    )


def waiting_feeder_item(status: dict, repo: str, number: int) -> dict:
    feeder = status.get("feeder")
    items = feeder.get("items") if isinstance(feeder, dict) else None
    wanted = str(number)
    for item in items if isinstance(items, list) else []:
        if (
            isinstance(item, dict)
            and isinstance(item.get("repo"), str)
            and REPO.fullmatch(item["repo"])
            and item["repo"].casefold() == repo.casefold()
            and item.get("issue") == wanted
            and item.get("state") in FEEDER_WAITING
        ):
            return item
    raise ApiError(404, "not-in-snapshot")


def tracked_pull(status: dict, repo: str, number: int) -> dict:
    tickets = status.get("tickets")
    for row in tickets if isinstance(tickets, list) else []:
        if not (
            isinstance(row, dict)
            and isinstance(row.get("repo"), str)
            and REPO.fullmatch(row["repo"])
            and row["repo"].casefold() == repo.casefold()
        ):
            continue
        pr = row.get("pr")
        if (
            isinstance(pr, (str, int))
            and not isinstance(pr, bool)
            and ISSUE_NUMBER.fullmatch(str(pr))
            and int(str(pr)) == number
        ):
            return row
    raise ApiError(404, "not-in-snapshot")


class ReadyIntake(NamedTuple):
    repo: str
    label: str
    digest: str
    trusted: frozenset[str]


class HoldRule(NamedTuple):
    repo: str
    label: str
    digest: str
    approver_digests: frozenset[str]


class LabelPlan(NamedTuple):
    repo: str
    number: int
    label: str
    digest: str
    exact: bool
    kind: Literal["issue", "pull"]
    add: bool


def ready_intake(status: dict, repo: str) -> ReadyIntake:
    row = project_row(status, repo)
    ready = row.get("ready") if row is not None else None
    if (
        row is not None
        and isinstance(ready, dict)
        and isinstance(ready.get("label"), str)
        and ready["label"]
        and isinstance(ready.get("label_hash"), str)
        and SHORT_HASH.fullmatch(ready["label_hash"])
        and isinstance(ready.get("trusted"), list)
    ):
        return ReadyIntake(
            row["repo"], ready["label"], ready["label_hash"],
            frozenset(login for login in ready["trusted"] if isinstance(login, str)),
        )
    raise ApiError(409, "no-ready-label")


def hold_rule(status: dict, repo: str) -> HoldRule:
    row = project_row(status, repo)
    hold = row.get("hold") if row is not None else None
    if (
        row is not None
        and isinstance(hold, dict)
        and isinstance(hold.get("label"), str)
        and hold["label"]
        and isinstance(hold.get("label_hash"), str)
        and SHORT_HASH.fullmatch(hold["label_hash"])
        and isinstance(hold.get("approver"), str)
        and hold["approver"]
        and isinstance(hold.get("approver_hash"), str)
        and SHORT_HASH.fullmatch(hold["approver_hash"])
    ):
        several = hold.get("approver_hashes", [])
        if isinstance(several, list) and all(
            isinstance(item, str) and SHORT_HASH.fullmatch(item) for item in several
        ):
            return HoldRule(
                row["repo"], hold["label"], hold["label_hash"], frozenset({hold["approver_hash"], *several})
            )
    raise ApiError(409, "no-hold-rule")


def parse_label_ref(ref: object) -> tuple[str, int]:
    if isinstance(ref, str) and LINEAR_KEY.fullmatch(ref):
        raise ApiError(400, "linear-ref")
    match = LABEL_REF.fullmatch(ref) if isinstance(ref, str) else None
    if match is None:
        raise ApiError(400, "bad-ref")
    return match[1], int(match[2])


def resolve_ready(
    status: dict, login: str, repo: str, number: int, entry: dict | None = None
) -> LabelPlan:
    if not open_blocker(status, repo, number):
        raise ApiError(404, "not-in-snapshot")
    ready = ready_intake(status, repo)
    if entry is not None:
        entry["label"] = ready.label
    if login not in ready.trusted:
        raise ApiError(403, "not-trusted")
    return LabelPlan(ready.repo, number, ready.label, ready.digest, exact=True, kind="issue", add=True)


def resolve_urgent(
    status: dict, login: str, repo: str, number: int, entry: dict | None = None
) -> LabelPlan:
    waiting_feeder_item(status, repo, number)
    project = project_row(status, repo)
    if project is None:
        raise ApiError(404, "not-in-snapshot")
    tracker = project.get("tracker")
    if tracker == "linear":
        raise ApiError(409, "linear-ticket")
    if tracker != "github":
        raise ApiError(409, "not-github")
    if entry is not None:
        entry["label"] = URGENT_LABEL
    return LabelPlan(
        project["repo"], number, URGENT_LABEL,
        short_digest(URGENT_LABEL.casefold()), exact=False, kind="issue", add=True,
    )


def resolve_hold(
    status: dict, login: str, repo: str, number: int, *, add: bool, entry: dict | None = None
) -> LabelPlan:
    row = tracked_pull(status, repo, number)
    project = project_row(status, repo)
    tracker = row.get("tracker")
    ticket_id = row.get("ticket_id")
    if (
        tracker == "linear"
        or (isinstance(ticket_id, str) and LINEAR_KEY.fullmatch(ticket_id))
        or (project is not None and project.get("tracker") == "linear")
    ):
        raise ApiError(409, "linear-ticket")
    if tracker != "github":
        raise ApiError(409, "not-github")
    hold = hold_rule(status, repo)
    if entry is not None:
        entry["label"] = hold.label
    signed_in = short_digest(login.casefold())
    if not any(hmac.compare_digest(signed_in, digest) for digest in hold.approver_digests):
        raise ApiError(403, "not-hold-approver")
    return LabelPlan(hold.repo, number, hold.label, hold.digest, exact=False, kind="pull", add=add)


LABEL_OPS: dict[str, Callable[[dict, str, str, int, dict | None], LabelPlan]] = {
    "ready": resolve_ready,
    "urgent": resolve_urgent,
    "hold": lambda status, login, repo, number, entry=None: resolve_hold(
        status, login, repo, number, add=True, entry=entry
    ),
    "release": lambda status, login, repo, number, entry=None: resolve_hold(
        status, login, repo, number, add=False, entry=entry
    ),
}


def comment_target(row: dict) -> Target | None:
    """The row's PR, else its GitHub issue. A Linear ticket has only its PR."""
    repo, pr, source = row["repo"], row.get("pr"), row.get("source")
    if REPO.fullmatch(repo) is None:
        return None
    if isinstance(pr, (str, int)) and not isinstance(pr, bool) and ISSUE_NUMBER.fullmatch(str(pr)):
        return Target(repo, int(pr), "pull")
    if isinstance(source, str) and source.startswith("#") and ISSUE_NUMBER.fullmatch(source[1:]):
        return Target(repo, int(source[1:]), "issue")
    return None


class Pin(NamedTuple):
    pinned: bool
    url: str | None = None
    error: str | None = None
    github_status: int | None = None
    retry: bool = False


def format_steer_note(op: str, job_id: str, login: str, text: str) -> str:
    quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in text.strip().splitlines())
    return f"**Steering note** ({op}) for job `{job_id[:8]}` from {login} via Mission Control\n\n{quoted}"


def pin_fields(pin: Pin | None) -> tuple[dict, dict]:
    if pin is None:
        return {"pinned": False}, {"pinned": False, "pin_result": None}
    if pin.pinned:
        return {"pinned": True, "pin_url": pin.url}, {"pinned": True, "pin_result": "posted"}
    status = {} if pin.github_status is None else {"github_status": pin.github_status}
    retry = {"retry": True} if pin.retry else {}
    return ({"pinned": False, "pin_error": pin.error, **status, **retry},
            {"pinned": False, "pin_result": pin.error, **status})


MAX_ASK_TEXT = 8000
ASK_CACHE_SECONDS = 60
ASK_READS_PER_MINUTE = 30
ASK_READ_WINDOW = 60
MAX_ASK_CACHE = 256


class Ask(NamedTuple):
    id: str
    author: str
    created_at: str
    url: str
    text: str
    truncated: bool
    parsed: dict


class AskedQuestion(NamedTuple):
    text: str
    options: tuple[str, ...]
    default: str | None
    tag: str | None


class StopQuote(NamedTuple):
    speaker: str
    link: str
    text: str


class AskOption(NamedTuple):
    name: str
    consequence: str


class StopAsk(NamedTuple):
    opening: str
    quotes: tuple[StopQuote, ...]
    options: tuple[AskOption, ...]


ORCH_HEADER = re.compile(r"<!--\s*orch:v1\b\s*(.*?)\s*-->|`orch:v1\b\s*(.*?)\s*`")
LIST_ITEM = re.compile(r"^(\s*)(?:[-*]|[0-9]+[.)])\s+(\S.*?)\s*$")
TAGGED = re.compile(r"\[(observable|default-able|product)\]\s+(\S.*)")
DEFAULT_LINE = re.compile(r"^(\s*)(?:(?:[-*]|[0-9]+[.)])\s+)?Default:\s*(\S.*?)\s*$")
FENCE_OPEN = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
QUESTIONS_HEADING = re.compile(
    r"(?:#{1,6}\s*)?(?:\*\*)?(?P<asked>questions(?P<mark>:\*\*|\*\*:?|:)?(?:\s+(?P<rest>.*))?)",
    re.IGNORECASE,
)
STOP_OPENING = re.compile(
    r"(?:The reviewer blocked .+ again in round \d+\."
    r"|Round \d+ reached the review cap with .+ still blocking\."
    r"|Blocking findings did not shrink in rounds \d+ and \d+: .+ still block\."
    r"|The reviewer called .+ unsatisfiable in round \d+\.)"
    r" Which option settles it\?"
)
SPEAKER_LINE = re.compile(r"(.+) \((\S+)\):")
OPTION_LINE = re.compile(r"- (.+?): (.*)")
SECTION_HEADING = re.compile(r"#{1,6}\s+\S.*|\*\*[^*]+\*\*:?|[^\W\d_][^:?]*:")
SETEXT_UNDERLINE = re.compile(r"\s{0,3}(?:=+|-+)\s*")
ASKS = re.compile(r"\?(?=[*_)\]\"'`]*(?:\s|$))")
NO_QUESTIONS = frozenset({"none", "n/a", "no questions"})
OPTIONS_LABEL = re.compile(r"\**options\**:\**", re.IGNORECASE)
WRITER_TAIL = re.compile(r"|None\.|- \[(?:observable|default-able|product)\] \S.*|  Default: .*")
BLOCKING_FINDING = re.compile(
    r"\[blocking\]\s+[*_`]*(f-[1-9][0-9]*)[*_`]*+(?![^\W_]|-[-*_`]*[^\W_])\s*(?:[:,.\u2013\u2014-]\s*)?(.*)",
    re.IGNORECASE,
)
BLOCK_MARKER = re.compile(r"(?P<bullet>[-+*])(?P<gap>[ \t]+|$)|(?P<number>[0-9]{1,9})[.)](?P<ordered_gap>[ \t]+|$)")
THEMATIC_BREAK = re.compile(r"(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})")
ATX_HEADING = re.compile(r"#{1,6}(?:[ \t]|$)")
FENCE_OPENING = re.compile(r"`{3,}(?=[^`]*$)|~{3,}")
QUOTE_MARKERS = re.compile(r"^(?: {0,3}(?:> ?|(?:[-+*]|[0-9]{1,9}[.)]) {1,4}(?=\S)))+")


def header_fields(first_line: str) -> list[str] | None:
    header = ORCH_HEADER.fullmatch(first_line.strip())
    return None if header is None else (header.group(1) or header.group(2) or "").split()


def is_question_handoff(first_line: str) -> bool:
    return "kind=questions" in (header_fields(first_line) or [])


def collapse_fences(lines: list[str]) -> list[str | None]:
    collapsed: list[str | None] = []
    index = 0
    while index < len(lines):
        opening = FENCE_OPEN.match(lines[index])
        if opening:
            fence = opening.group(1)
            closing = re.compile(rf" {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*")
            end = next((j for j in range(index + 1, len(lines)) if closing.fullmatch(lines[j])), None)
            if end is not None:
                collapsed.append(None)
                index = end + 1
                continue
        collapsed.append(lines[index])
        index += 1
    return collapsed


def choices(indent: int, following: list[str | None]) -> list[tuple[int, re.Match]]:
    found_choices: list[tuple[int, re.Match]] = []
    for offset, line in enumerate(following):
        if line is None:
            break
        default_match = DEFAULT_LINE.match(line)
        item_match = None if default_match else LIST_ITEM.match(line)
        found = default_match or item_match
        if found is None:
            labelled = indent < 0 and not found_choices and OPTIONS_LABEL.fullmatch(line.strip())
            if line.strip() and not labelled:
                break
            continue
        if len(found.group(1)) <= indent or (item_match and TAGGED.fullmatch(item_match.group(2))):
            break
        found_choices.append((offset, found))
    return found_choices


def introduces_questions(found: list[tuple[int, re.Match]]) -> bool:
    items = [match for _, match in found if match.re is LIST_ITEM]
    top = min((len(match.group(1)) for match in items), default=0)
    return bool(items) and all(ASKS.search(match.group(2)) for match in items if len(match.group(1)) == top)


def asked_question(item: str, indent: int, following: list[str | None]) -> AskedQuestion:
    tagged = TAGGED.fullmatch(item)
    tag, text = tagged.groups() if tagged else (None, item)
    found = [match for _, match in choices(indent, following)]
    options = tuple(match.group(2) for match in found if match.re is LIST_ITEM)
    defaults = [match.group(2) for match in found if match.re is DEFAULT_LINE]
    return AskedQuestion(text, options, defaults[-1] if defaults else None, tag)


def is_none_marker(text: str) -> bool:
    return text.strip("*: \t").rstrip(".").lower() in NO_QUESTIONS


def is_section_title(lines: list[str | None], index: int) -> bool:
    line = lines[index]
    if not line or not line.strip():
        return False
    underline = lines[index + 1] if index + 1 < len(lines) else None
    return bool(SECTION_HEADING.fullmatch(line.strip())
                or (underline is not None and SETEXT_UNDERLINE.fullmatch(underline)))


def is_restatement_title(line: str) -> bool:
    return line.strip("#*:=- \t").lower() == "restatement"


def is_questions_heading(heading: re.Match, in_restatement: bool) -> bool:
    line = heading.group(0)
    if line.startswith(("#", "**")) or not heading.group("rest"):
        return True
    return not in_restatement and bool(heading.group("mark") or ASKS.search(line))


def writer_questions(first: str, lines: list[str]) -> list[AskedQuestion] | None:
    marks = [i for i, line in enumerate(lines) if line.strip() == "**Questions**"]
    if not marks or lines[0].strip() != "**Restatement**":
        return None
    if len(marks) > 1 and "from=grok-bot" not in (header_fields(first) or []):
        return None
    tail = lines[marks[-1] + 1:]
    return section_questions(tail) if all(WRITER_TAIL.fullmatch(line) for line in tail) else None


def parse_questions(body: str) -> list[AskedQuestion] | None:
    first, *rest = body.splitlines() or [""]
    if not is_question_handoff(first):
        return None
    writer = writer_questions(first, rest)
    if writer is not None:
        return writer
    lines = collapse_fences(rest)
    headings: list[tuple[int, re.Match]] = []
    cut = None
    in_restatement = False
    for i, line in enumerate(lines):
        heading = None if line is None else QUESTIONS_HEADING.fullmatch(line.strip())
        if heading and is_questions_heading(heading, in_restatement):
            headings.append((i, heading))
            in_restatement = False
        elif is_section_title(lines, i):
            in_restatement = is_restatement_title(line)
            if not headings and cut is None:
                cut = i
    if not headings:
        return section_questions(lines)
    preamble = lines[:min(headings[0][0], len(lines) if cut is None else cut)]
    asked = [q for q in section_questions(preamble) if q.tag or ASKS.search(q.text)]
    ends = [i for i, _ in headings[1:]] + [len(lines)]
    return asked + [question for (start, heading), end in zip(headings, ends)
                    for question in section_questions([*inline_question(heading), *lines[start + 1:end]])]


def inline_question(heading: re.Match) -> list[str]:
    if not heading.group("rest"):
        return []
    return [heading.group("rest") if heading.group("mark") else heading.group("asked")]


def section_questions(lines: list[str | None]) -> list[AskedQuestion]:
    prose = [i for i, line in enumerate(lines)
             if line and line.strip() and not LIST_ITEM.match(line) and not DEFAULT_LINE.match(line)]
    owners: list[int] = []
    owned: set[int] = set()
    for i in prose:
        found = choices(-1, lines[i + 1:]) if ASKS.search(lines[i]) else []
        if found and not introduces_questions(found):
            owners.append(i)
            owned.update(i + 1 + offset for offset, _ in found)
    items = [(i, match) for i, line in enumerate(lines)
             if i not in owned and line is not None and not DEFAULT_LINE.match(line)
             and (match := LIST_ITEM.match(line))]
    asked: list[tuple[int, AskedQuestion]] = []
    if items:
        top = min(len(match.group(1)) for _, match in items)
        asked = [(i, asked_question(match.group(2), top, lines[i + 1:]))
                 for i, match in items if len(match.group(1)) == top]
    if any(q.tag or ASKS.search(q.text) or q.options or q.default for _, q in asked):
        questions = [question for _, question in sorted(
            asked + [(i, asked_question(lines[i].strip(), -1, lines[i + 1:])) for i in owners])]
    else:
        asking = [i for i in prose if ASKS.search(lines[i])] or prose[:1]
        questions = ([asked_question(lines[i].strip(), -1, lines[i + 1:]) for i in asking]
                     or [question for _, question in asked])
    return [q for q in questions if not is_none_marker(q.text)]


def parse_stop(body: str) -> StopAsk | None:
    lines = body.splitlines()
    if lines and ORCH_HEADER.fullmatch(lines[0].strip()):
        lines = lines[1:]
    parts = [list(group) for filled, group in itertools.groupby(lines, key=bool) if filled]
    if len(parts) < 2 or len(parts[0]) != 1 or not STOP_OPENING.fullmatch(parts[0][0]):
        return None
    quotes = []
    for speaker, *quoted in parts[1:-1]:
        match = SPEAKER_LINE.fullmatch(speaker)
        if match is None or not all(line.startswith(">") for line in quoted):
            return None
        text = "\n".join(line[1:].removeprefix(" ") for line in quoted)
        quotes.append(StopQuote(match.group(1), match.group(2), text))
    heading, *listed = parts[-1]
    options = [OPTION_LINE.fullmatch(line) for line in listed]
    if heading != "Options:" or not options or None in options:
        return None
    return StopAsk(parts[0][0], tuple(quotes), tuple(AskOption(*option.groups()) for option in options))


class ListItem(NamedTuple):
    content: int
    fresh: bool


def list_item_leads(lines: list[str]) -> list[str]:
    """The leading paragraph of each CommonMark list item, outside blockquotes and code."""
    leads: list[str] = []
    items: list[ListItem] = []
    lead: list[str] | None = None
    paragraph: str | None = None
    fence: tuple[str, int, int] | None = None

    def close_paragraph() -> None:
        nonlocal lead, paragraph
        if lead is not None:
            leads.append(" ".join(" ".join(lead).split()))
        lead, paragraph = None, None

    for raw in lines:
        line = raw.expandtabs(4)
        text = line.lstrip(" ")
        indent = len(line) - len(text)
        if fence is not None:
            mark, width, column = fence
            if text and indent < column:
                fence = None
            else:
                if indent - column <= 3 and re.fullmatch(rf"{re.escape(mark)}{{{width},}}[ \t]*", text):
                    fence = None
                continue
        if not text.strip():
            close_paragraph()
            if items and items[-1].fresh:
                items.pop()
            continue
        depth = len(items)
        while depth and indent < items[depth - 1].content:
            depth -= 1
        while True:
            base = items[depth - 1].content if depth else 0
            relative = indent - base
            marker = BLOCK_MARKER.match(text)
            if paragraph:
                inner = items[-1].content if items else 0
                outer = items[-2].content if len(items) > 1 else 0
                if indent - inner >= 4 or (marker and items and indent - outer >= 4 and indent < inner):
                    break
                if paragraph == "text" and SETEXT_UNDERLINE.fullmatch(text) and depth == len(items):
                    lead, paragraph = None, None
                    text = ""
                    break
                interrupts = (
                    text.startswith(">") or FENCE_OPENING.match(text)
                    or ATX_HEADING.match(text) or THEMATIC_BREAK.fullmatch(text)
                    or (marker and (paragraph == "quote" or indent < inner or (
                        marker.group("number") in (None, "1") and text[marker.end():].strip())))
                )
                if not interrupts:
                    break
                close_paragraph()
            del items[depth:]
            fresh = bool(items) and items[-1].fresh
            if fresh:
                items[-1] = ListItem(items[-1].content, False)
            if relative >= 4:
                text = ""
                break
            if text.startswith(">"):
                quoted = QUOTE_MARKERS.sub("", text)
                inside = quoted.lstrip(" ")
                starts_block = (len(quoted) - len(inside) >= 4 or BLOCK_MARKER.match(inside) or FENCE_OPENING.match(inside)
                                or ATX_HEADING.match(inside) or THEMATIC_BREAK.fullmatch(inside))
                paragraph = "quote" if inside.strip() and not starts_block else None
                text = ""
                break
            opening = FENCE_OPENING.match(text)
            if opening:
                fence = (opening.group(0)[0], len(opening.group(0)), base)
                text = ""
                break
            if ATX_HEADING.match(text) or THEMATIC_BREAK.fullmatch(text):
                text = ""
                break
            if marker:
                gap = len(marker.group("gap") or marker.group("ordered_gap") or "")
                rest = text[marker.end():]
                width = indent + marker.end() - gap
                if not rest.strip():
                    items.append(ListItem(width + 1, True))
                    text = ""
                    break
                if gap > 4:
                    items.append(ListItem(width + 1, False))
                    text = ""
                    break
                items.append(ListItem(width + gap, True))
                depth = len(items)
                indent = width + gap
                text = rest
                continue
            paragraph = "text"
            lead = [] if fresh else None
            break
        if text and lead is not None:
            lead.append(text.strip())
    close_paragraph()
    return leads


def parse_verdict(body: str) -> dict | None:
    first, *rest = body.splitlines() or [""]
    fields = header_fields(first) or []
    if "kind=verdict" not in fields:
        return None
    verdict = next((field.removeprefix("verdict=") for field in fields if field.startswith("verdict=")), None)
    findings = [
        {"id": found.group(1), "text": found.group(2).strip()}
        for lead in list_item_leads(rest)
        if (found := BLOCKING_FINDING.fullmatch(lead))
    ]
    return {"kind": "verdict", "verdict": verdict, "findings": findings}


def parse_ask(body: str) -> dict:
    stop = parse_stop(body)
    if stop is not None:
        return {"kind": "stop", "opening": stop.opening, "quotes": [quote._asdict() for quote in stop.quotes],
                "options": [option._asdict() for option in stop.options]}
    questions = parse_questions(body)
    if questions is not None:
        return {"kind": "questions", "questions": [question._asdict() for question in questions]}
    return parse_verdict(body) or {}


def snapshot_names_comment(status: dict, repo: str, comment_id: str) -> bool:
    tickets = status.get("tickets")
    return any(
        isinstance(row, dict)
        and isinstance(row.get("repo"), str)
        and row["repo"].casefold() == repo.casefold()
        and isinstance(row.get("wait"), dict)
        and row["wait"].get("comment_id") == comment_id
        for row in (tickets if isinstance(tickets, list) else [])
    )


def _listed(container: dict, key: str) -> list:
    value = container.get(key)
    return value if isinstance(value, list) else []


def running_job(status: dict, job_id: str) -> dict:
    parts = [job_id[:16], job_id[16:]]
    for state in ("running", "queued"):
        for row in _listed(status, state):
            if isinstance(row, dict) and row.get("job_parts") == parts:
                if state != "running" or row.get("stoppable") is not True:
                    raise ApiError(409, "job-not-running")
                return row
    raise ApiError(404, "not-in-snapshot")


def records_name_verdict(records: dict, repo: str, comment_id: str) -> bool:
    return any(
        isinstance(record, dict)
        and isinstance(record.get("repo"), str)
        and record["repo"].casefold() == repo.casefold()
        and any(
            isinstance(job, dict) and job.get("verdict") == comment_id
            for visit in _listed(record, "visits")
            if isinstance(visit, dict)
            for job in _listed(visit, "jobs")
        )
        for record in records.values()
    )


def read_ticket_records(source: DirSource | DirectSource) -> dict:
    try:
        snapshot = json.loads(source.read("tickets.json") or b"null")
    except SnapshotUnavailable:
        raise ApiError(503, "snapshot-unavailable") from None
    except ValueError:
        return {}
    records = snapshot.get("tickets") if isinstance(snapshot, dict) else None
    return records if isinstance(records, dict) else {}


def read_ask(comment_id: str, comment: dict) -> Ask:
    user = comment.get("user")
    author = user.get("login") if isinstance(user, dict) else None
    created_at, url, body = comment.get("created_at"), comment.get("html_url"), comment.get("body")
    if not (isinstance(author, str) and isinstance(created_at, str)
            and isinstance(url, str) and isinstance(body, str)):
        raise ApiError(502, "github")
    return Ask(comment_id, author, created_at, url, body[:MAX_ASK_TEXT],
               len(body) > MAX_ASK_TEXT, parse_ask(body))


class AskReads:
    def __init__(self) -> None:
        self.clock: Callable[[], float] = time.monotonic
        self.lock = threading.Lock()
        self.cache: dict[tuple[str, str], tuple[float, Ask]] = {}
        self.reads: dict[str, list[float]] = {}
        self.fills: dict[tuple[str, str], tuple[int, int]] = {}
        self.started = 0

    def read(self, session_id: str, repo: str, comment_id: str,
             fetch: Callable[[], Ask]) -> Ask:
        key = (repo.casefold(), comment_id)
        now = self.clock()
        with self.lock:
            cached = self.cache.get(key)
            if cached is not None and now - cached[0] < ASK_CACHE_SECONDS:
                return cached[1]
            self.reads = {sid: kept for sid, times in self.reads.items()
                          if (kept := [t for t in times if now - t < ASK_READ_WINDOW])}
            times = self.reads.setdefault(session_id, [])
            if len(times) >= ASK_READS_PER_MINUTE:
                raise ApiError(429, "rate-limited",
                               retry_after=math.ceil(times[0] + ASK_READ_WINDOW - now))
            times.append(now)
            self.started += 1
            fill = self.started
            self.fills[key] = (self.fills.get(key, (0, 0))[0] + 1, fill)
        ask = None
        try:
            ask = fetch()
        finally:
            with self.lock:
                running, newest = self.fills.pop(key)
                if running > 1:
                    self.fills[key] = (running - 1, newest)
                if ask is not None and fill == newest:
                    self.cache = {k: entry for k, entry in self.cache.items()
                                  if now - entry[0] < ASK_CACHE_SECONDS}
                    while len(self.cache) >= MAX_ASK_CACHE:
                        self.cache.pop(next(iter(self.cache)))
                    self.cache[key] = (now, ask)
        return ask


def _audit_value(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 256 else None


class Audit:
    """The append-only action record. Each line is one os.write on an
    O_APPEND descriptor, so concurrent request threads never interleave."""

    def __init__(self, path: Path):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | NOFOLLOW, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError(f"{path} is not a regular file")
        self.fd = fd

    def append(self, entry: dict) -> None:
        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
        try:
            os.write(self.fd, line)
        except OSError:
            # The reply must still reach the page: the comment may already be posted.
            sys.stderr.write("factory-dashboard-http: audit write failed\n")

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def spool_bytes(request: dict) -> bytes:
    return (json.dumps(request, sort_keys=True) + "\n").encode()


class SteerSpool:
    def __init__(self, path: Path):
        try:
            from lib import steer_control
        except Exception as exc:
            raise ConfigError(f"DASHBOARD_STEER_SPOOL needs lib.steer_control: {exc}") from None
        self.lib = steer_control
        self.path = path
        try:
            with contextlib.ExitStack() as cleanup:
                self.fd = open_root(path)
                cleanup.callback(self.close)
                if os.fstat(self.fd).st_mode & stat.S_IRWXO:
                    raise ConfigError("DASHBOARD_STEER_SPOOL must give the world no access")
                cleanup.pop_all()
        except OSError as exc:
            raise ConfigError(f"DASHBOARD_STEER_SPOOL cannot be opened: {exc}") from None

    def enqueue(self, request: SteerRequest | Mapping[str, object]) -> Path:
        try:
            current = self.path.lstat()
            if (not stat.S_ISDIR(current.st_mode) or current.st_mode & stat.S_IRWXO
                    or not os.path.samestat(current, os.fstat(self.fd))):
                raise ApiError(500, "spool")
            return self.lib.enqueue_request(self.path, request)
        except OSError:
            raise ApiError(500, "spool") from None

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class Spool:
    """The settings request directory, pinned like the served root. This
    process is its only writer, so the lock makes the pending cap exact, and
    stamps requested_at so no request is written before an earlier-stamped one."""

    def __init__(self, path: Path):
        self.fd = open_root(path)
        self.lock = threading.Lock()
        self.stamped = ""
        self.nudges: collections.deque[dict] = collections.deque(maxlen=MAX_NUDGES)

    def submit(self, request: dict, applied: set[str], limit: int | None = None) -> None:
        with self.lock:
            self.stamped = max(self.stamped, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            request["requested_at"] = self.stamped
            data = spool_bytes(request)
            if limit is not None and len(data) > limit:
                raise ApiError(400, "too-large")
            pending = 0
            for name in os.listdir(self.fd):
                found = REQUEST_FILE.fullmatch(name)
                if found is None:
                    continue
                if found[1] in applied:
                    with contextlib.suppress(OSError):
                        os.unlink(name, dir_fd=self.fd)
                else:
                    pending += 1
            if pending >= MAX_PENDING:
                raise ApiError(429, "busy")
            self._write(request["id"], data)

    def _write(self, request_id: str, data: bytes) -> None:
        temp, final = f".{request_id}.tmp", f"{request_id}.json"
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW
            with os.fdopen(os.open(temp, flags, 0o640, dir_fd=self.fd), "wb") as handle:
                os.fchmod(handle.fileno(), 0o640)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(temp, final, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=self.fd)
            raise ApiError(500, "spool") from None

    def nudge(self, repo: str, ticket_id: str, at: str) -> None:
        """Best effort hint that wakes the poller (#3906). The dot name never
        matches REQUEST_FILE, so settings apply and the pending cap ignore it."""
        temp = f"{NUDGE_FILE}.tmp"
        with self.lock:
            self.nudges.append({"repo": repo, "ticket_id": ticket_id, "at": at})
            try:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=self.fd)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW
                with os.fdopen(os.open(temp, flags, 0o640, dir_fd=self.fd), "wb") as handle:
                    os.fchmod(handle.fileno(), 0o640)
                    handle.write(json.dumps(list(self.nudges)).encode())
                    handle.flush()
                    os.fsync(handle.fileno())
                os.rename(temp, NUDGE_FILE, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(temp, dir_fd=self.fd)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


RELAY_FILE = re.compile(r"[A-Za-z0-9_-]{16,64}\.(code|callback|secret|cancel)")
CODE_SECONDS = 120
CANCEL_SECONDS = 900
RELAY_AGES = {"code": CODE_SECONDS, "callback": CODE_SECONDS, "secret": CODE_SECONDS, "cancel": CANCEL_SECONDS}
MAX_VIEW = 4096
MAX_SIGNINS = 8
ATTEMPT_SECONDS = 20 * 60
SWEEP_SECONDS = 5
SIGNIN_URLS = {
    "claude": re.compile(
        r"https://(?:claude\.com|claude\.ai)/(?:cai/)?oauth/authorize"
        r"(?:\?(?:z-[A-Za-z0-9_-]{32,128}|(?!z-)[A-Za-z0-9._~%&=+-]*))?"
    ),
    "codex": re.compile(r"https://auth\.openai\.com/codex/device"),
    "cursor": re.compile(
        r"https://(?:www\.)?(?:cursor\.com|authenticator\.cursor\.sh)"
        r"/[A-Za-z0-9._~/%+-]+(?:\?[A-Za-z0-9._~%&=+-]*)?"
    ),
    "gemini": re.compile(r"https://accounts\.google\.com/o/oauth2/(?:v2/)?auth(?:\?[A-Za-z0-9._~%&=+-]*)?"),
}
SIGNIN_CODE = re.compile(r"[A-Z0-9]{4}-[A-Z0-9]{4,5}")
PASTE_CODE = re.compile(r"[A-Za-z0-9._~#-]{8,512}")
CALLBACK_URL = re.compile(r"^http://(?:127\.0\.0\.1|localhost):([0-9]{4,5})/[!-~]{0,2000}$")
SIGNIN_STATES = ("accepted", "preparing", "launching", "awaiting-url", "awaiting-code",
                 "awaiting-callback", "awaiting-approval", "verifying")
SIGNIN_RESULTS = ("ok", "mismatch", "expired", "cancelled", "failed", "refused")
SIGNIN_ERROR = re.compile(r"[A-Za-z0-9 :._-]{1,80}")


class RelayDir:
    def __init__(self, path: Path):
        self.fd = open_root(path)

    def read_view(self, rid: str) -> dict | None:
        name = f"{rid}.relay"
        fd: int | None = None
        for _ in range(OPEN_UNDER_RETRIES + 1):
            try:
                candidate = os.open(name, os.O_RDONLY | os.O_NONBLOCK | NOFOLLOW, dir_fd=self.fd)
            except PermissionError:
                print(
                    f"factory-dashboard-http: permission denied reading sign-in relay {name} "
                    "(check group/setgid 2770 on DASHBOARD_SIGNIN_RELAY)",
                    file=sys.stderr,
                    flush=True,
                )
                return {"result": "failed", "error": "relay-unreadable"}
            except OSError:
                return None
            try:
                info = os.fstat(candidate)
            except OSError:
                os.close(candidate)
                return None
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                fd = candidate
                break
            os.close(candidate)
            if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 0):
                return None
        if fd is None:
            return None
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_VIEW + 1)
        try:
            view = json.loads(data) if len(data) <= MAX_VIEW else None
        except ValueError:
            return None
        return view if isinstance(view, dict) else None

    def write(self, rid: str, kind: str, data: bytes) -> bool:
        if kind not in RELAY_AGES:
            raise ValueError(f"bad relay file kind {kind!r}")
        final = f"{rid}.{kind}"
        try:
            os.lstat(final, dir_fd=self.fd)
            return False
        except FileNotFoundError:
            pass
        temp = f".{final}.{secrets.token_hex(6)}.tmp"
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW
            with os.fdopen(os.open(temp, flags, 0o640, dir_fd=self.fd), "wb") as handle:
                os.fchmod(handle.fileno(), 0o640)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(temp, final, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=self.fd)
            raise
        return True

    def sweep(self, now: float) -> list[str]:
        removed = []
        for name in os.listdir(self.fd):
            found = RELAY_FILE.fullmatch(name)
            if found is None:
                continue
            try:
                if now - os.lstat(name, dir_fd=self.fd).st_mtime >= RELAY_AGES[found[1]]:
                    os.unlink(name, dir_fd=self.fd)
                    removed.append(name)
            except FileNotFoundError:
                continue
        return removed

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class SignInAttempt:
    def __init__(self, session_id: str, harness: str, started: float):
        self.session_id = session_id
        self.harness = harness
        self.started = started
        self.code_used = False
        self.finished = False


class SignIns:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.attempts: dict[str, SignInAttempt] = {}

    def _prune(self, now: float) -> None:
        self.attempts = {rid: attempt for rid, attempt in self.attempts.items()
                         if now - attempt.started < ATTEMPT_SECONDS}

    def add(self, rid: str, session_id: str, harness: str) -> None:
        now = time.monotonic()
        with self.lock:
            self._prune(now)
            while len(self.attempts) >= MAX_SIGNINS:
                self.attempts.pop(next(iter(self.attempts)))
            self.attempts[rid] = SignInAttempt(session_id, harness, now)

    def find(self, rid: object, session_id: str) -> SignInAttempt:
        with self.lock:
            self._prune(time.monotonic())
            attempt = self.attempts.get(rid) if isinstance(rid, str) else None
        if attempt is None or not secrets.compare_digest(attempt.session_id, session_id):
            raise ApiError(404, "no-attempt")
        return attempt

    def mark_finished(self, rid: str) -> None:
        with self.lock:
            attempt = self.attempts.get(rid)
            if attempt is not None:
                attempt.finished = True

    def has_active(self, relay: RelayDir | None = None) -> bool:
        with self.lock:
            self._prune(time.monotonic())
            live = [(rid, attempt) for rid, attempt in self.attempts.items() if not attempt.finished]
        if not live:
            return False
        if relay is None:
            return True
        active = False
        for rid, _ in live:
            view = relay.read_view(rid)
            if isinstance(view, dict) and view.get("result") in SIGNIN_RESULTS:
                self.mark_finished(rid)
            else:
                active = True
        return active

    def use_code(self, attempt: SignInAttempt, write: Callable[[], bool]) -> None:
        with self.lock:
            if attempt.code_used:
                raise ApiError(409, "code-used")
            try:
                written = write()
            except OSError:
                written = False
            if not written:
                raise ApiError(500, "relay")
            attempt.code_used = True


def _fullmatch(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


_ISO_EXPIRES = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")


def _signin_expires_at(value: object) -> int | float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    if isinstance(value, str) and _ISO_EXPIRES.fullmatch(value) is not None:
        try:
            iso = value[:-1] + "+00:00" if value.endswith("Z") else value
            ts = datetime.fromisoformat(iso).timestamp()
            return ts if math.isfinite(ts) else None
        except ValueError:
            return None
    return None


def sanitized_signin_view(harness: str, view: dict | None) -> dict:
    view = view or {}
    state, expires, result = view.get("state"), view.get("expires_at"), view.get("result")
    raw_port = view.get("callback_port")
    cb_port = raw_port if type(raw_port) is int and 1024 <= raw_port <= 65535 else None
    return {
        "state": state if isinstance(state, str) and state in SIGNIN_STATES else "accepted",
        "url": view.get("url") if _fullmatch(SIGNIN_URLS[harness], view.get("url")) else None,
        "code": view.get("code") if harness == "codex" and _fullmatch(SIGNIN_CODE, view.get("code"))
        else None,
        **({} if cb_port is None else {"callback_port": cb_port}),
        "expires_at": _signin_expires_at(expires),
        "result": result if isinstance(result, str) and result in SIGNIN_RESULTS else None,
        "error": view.get("error") if _fullmatch(SIGNIN_ERROR, view.get("error")) else None,
    }


def cookie(name: str, value: str, max_age: int, *, secure: bool = False, path: str = "/api") -> str:
    suffix = "; Secure" if secure else ""
    return f"{name}={value}; HttpOnly; SameSite=Strict; Path={path}; Max-Age={max_age}{suffix}"


class SnapshotHandler(BaseHTTPRequestHandler):
    server_version = "factory-dashboard"
    sys_version = ""
    timeout = 15  # a client that stalls mid-request is dropped
    _renewal_cookies: list[str]

    def log_message(self, format: str, *args: object) -> None:
        pass

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        path = urlsplit(getattr(self, "path", "") or "").path
        status = int(code) if isinstance(code, int) else "-"
        method = getattr(self, "command", None) or "-"
        sys.stderr.write(f"{method} {path or '-'} {status} {self.client_address[0]}\n")

    def _action_client(self) -> str:
        actions: Actions | None = self.server.actions  # type: ignore[attr-defined]
        own = actions.config.own_address if actions is not None else None
        client = action_client(
            self.client_address[:2],
            self.connection.getsockname()[:2],
            self.headers.get("X-Forwarded-For") or "",
            own,
        )
        if ":" in client:
            return tailnet_ipv4(client) or client
        return client

    def do_GET(self) -> None:
        self._renewal_cookies = []
        if self._api_get():
            return
        self._serve(body=True)

    def do_HEAD(self) -> None:
        self._renewal_cookies = []
        if self._api_head():
            return
        self._serve(body=False)

    def _current(self, actions: Actions, *, renew: bool = True) -> Session | None:
        client = self._action_client()
        sent = self._cookies("factory_session")
        if len(sent) > 1:
            # The session this page was drawn for, then one with a live GitHub token, then the first.
            csrf = self.headers.get("X-Factory-CSRF", "").encode()
            opened = [(raw, found) for raw in sent if (found := actions.lookup_no_renew(raw, client))]
            opened.sort(key=lambda item: (
                not secrets.compare_digest(csrf, item[1].csrf.encode()), not item[1].token))
            sent = [raw for raw, _ in opened]
        if not sent:
            return None
        raw_cookie = sent[0]
        if not renew:
            return actions.lookup_no_renew(raw_cookie, client)
        session, renewed = actions.current_with_renewal(raw_cookie, client)
        if renewed:
            self._renewal_cookies.append(
                cookie(
                    "factory_session",
                    raw_cookie,
                    actions.config.session_seconds,
                    secure=self._is_https(),
                    path="/" if actions.config.require_auth_reads else "/api",
                )
            )
        return session

    def do_POST(self) -> None:
        self._renewal_cookies = []
        assert isinstance(self.server, SnapshotServer)
        actions = self.server.actions
        path = urlsplit(self.path).path
        if actions is None and (STEER_PATH.fullmatch(path) or QA_RULING_PATH.fullmatch(path)):
            self._json(404, {"error": "not-found"})
            return
        if actions is None:
            self.send_error(501, f"Unsupported method ({self.command!r})")
            return
        route = self.server.post_routes.get(path)
        if route is None and self.server.steer is not None and STEER_PATH.fullmatch(path):
            route = (SnapshotHandler._steer, True)
        if (route is None and self.server.spool is not None and isinstance(self.server.source, DirectSource)
                and QA_RULING_PATH.fullmatch(path)):
            route = (SnapshotHandler._qa_ruling, True)
        if route is None or not actions.allows(self._action_client()):
            self._json(404, {"error": "not-found"})
            return
        handler, needs_session = route
        try:
            payload = self._read_json()
            renew = handler is not SnapshotHandler._signout
            session = self._session(actions, renew=renew) if needs_session else None
            if (handler not in (SnapshotHandler._head, SnapshotHandler._label_state)
                    and not self.server.admit_mutation(self.connection)):
                return
            status, body, cookies = handler(self, actions, session, payload)
        except ApiError as exc:
            self._json(exc.status, exc.body, self._ended_session_cookies(actions, exc))
            return
        self._json(status, body, cookies)

    def _ended_session_cookies(self, actions: Actions, exc: ApiError) -> list[str]:
        if exc.body.get("error") != "wrong-author":
            return []
        self._renewal_cookies = []
        return self._cleared_session_cookies()

    def _cleared_session_cookies(self, keep: str | None = None) -> list[str]:
        """A clearing cookie for each path a session cookie can have, but `keep`."""
        return [
            cookie("factory_session", "", 0, secure=self._is_https(), path=path)
            for path in ("/", "/api") if path != keep
        ]

    def _api_head(self) -> bool:
        assert isinstance(self.server, SnapshotServer)
        actions = self.server.actions
        if actions is None:
            return False
        frame = JOB_BROWSER_FRAME.fullmatch(urlsplit(self.path).path)
        if frame is None:
            return False
        if self.server._replay_source is None:
            self._json(404, {"error": "not-found"}, body=False)
            return True
        self._job_browser_frame(actions, self._action_client(), frame[1], frame[2], body=False)
        return True

    def _api_get(self) -> bool:
        assert isinstance(self.server, SnapshotServer)
        actions = self.server.actions
        path = urlsplit(self.path).path
        if actions is None or not (path == "/api" or path.startswith("/api/")):
            return False
        relay = self.server.relay
        client_ip = self._action_client()
        replay_source = self.server._replay_source
        stream = JOB_STREAM.fullmatch(path) if replay_source else None
        frame = JOB_BROWSER_FRAME.fullmatch(path) if replay_source and stream is None else None
        source = self.server.source
        qa_run = QA_RUN_DETAIL_PATH.fullmatch(path) if isinstance(source, DirectSource) else None
        if stream is not None:
            self._job_stream(actions, client_ip, stream[1])
        elif frame is not None:
            self._job_browser_frame(actions, client_ip, frame[1], frame[2], body=True)
        elif qa_run is not None:
            self._qa_run(actions, source, client_ip, qa_run[1])
        elif not actions.allows(client_ip):
            self._json(404, {"error": "not-found"})
        elif path == "/api/session":
            session = self._current(actions)
            direct = isinstance(source, DirectSource)
            signin = {"account_signin": relay is not None, "direct": direct,
                      "replay": replay_source is not None, "qa_detail": direct}
            if session is None:
                self._json(200, {"signed_in": False, **signin})
            else:
                steer = actions.config.steer_spool is not None and is_approver(actions, session)
                self._json(200, {"signed_in": True, "login": session.login, "csrf": session.csrf,
                                 **signin, "steer": steer})
        elif path == "/api/ask":
            self._ask(actions)
        elif path == "/api/accounts/signin" and relay is not None:
            self._signin_status(actions, relay)
        else:
            self._json(404, {"error": "not-found"})
        return True

    def _require_replay_approver(self, actions: Actions, client_ip: str, *, body: bool = True) -> bool:
        if not actions.allows(client_ip):
            self._json(403, {"error": "forbidden-client"}, body=body)
            return False
        session = self._current(actions)
        if session is None:
            self._json(401, {"error": "no-session"}, body=body)
            return False
        try:
            require_approver(actions, session)
        except ApiError as exc:
            self._json(exc.status, exc.body, body=body)
            return False
        return True

    def _qa_run(self, actions: Actions, source: DirectSource, client_ip: str, run_id: str) -> None:
        if not self._require_replay_approver(actions, client_ip):
            return
        try:
            if QA_RUN_DETAIL_ID.fullmatch(run_id) is None:
                raise ApiError(400, "bad-run-id")
            detail = source.qa_run_detail(run_id)
            if detail is None:
                raise ApiError(404, "not-found")
        except ApiError as exc:
            self._json(exc.status, exc.body)
            return
        self._json(200, detail)

    def _qa_ruling(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None and isinstance(self.server, SnapshotServer)
        require_approver(actions, session)
        run_id = QA_RULING_PATH.fullmatch(urlsplit(self.path).path)[1]
        if QA_RUN_DETAIL_ID.fullmatch(run_id) is None:
            raise ApiError(400, "bad-run-id")
        if not {"ruling"} <= payload.keys() <= {"ruling", "reason"}:
            raise ApiError(400, "bad-keys")
        if payload["ruling"] not in ("right", "wrong"):
            raise ApiError(400, "bad-ruling")
        if "reason" in payload and not (
            _is_utf8_string(payload["reason"]) and len(payload["reason"]) <= QA_RULING_REASON_LIMIT
        ):
            raise ApiError(400, "bad-reason")
        source = self.server.source
        assert isinstance(source, DirectSource)
        detail = source.qa_run_detail(run_id)
        if detail is None:
            raise ApiError(404, "not-found")
        if detail["state"] != "reported":
            raise ApiError(409, "not-reported")
        request = {**payload, "target": "qa-ruling", "run_id": run_id,
                   "id": secrets.token_urlsafe(16), "actor": session.login}
        self.server.spool.submit(request, applied_ids(read_status(source)))
        source.forget_qa_run(run_id)
        return 202, {"queued": True, "id": request["id"]}, []

    def _job_stream(self, actions: Actions, client_ip: str, job_id: str) -> None:
        seen = actions.endings  # read before the session, so no sign-out falls in between

        def held() -> bool:
            nonlocal seen
            if actions.endings == seen:
                return True
            seen = actions.endings
            return self._current(actions, renew=False) is not None

        if not self._require_replay_approver(actions, client_ip):
            return
        last = self.headers.get("Last-Event-ID", "")
        after = int(last) if LAST_EVENT_ID.fullmatch(last) else 0
        with self.server._replay_source.open(job_id) as replay:  # type: ignore[attr-defined]
            if replay is None:
                self._json(404, {"error": "not-found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            for key, value in {**SECURITY_HEADERS, "X-Accel-Buffering": "no"}.items():
                self.send_header(key, value)
            for value in self._renewal_cookies:
                self.send_header("Set-Cookie", value)
            self.send_header("Connection", "close")
            self.end_headers()
            follow_replay(self.server._replay_source, job_id, replay, after,  # type: ignore[attr-defined]
                          self.wfile, self.connection, self.server.draining, held)  # type: ignore[attr-defined]

    def _job_browser_frame(
        self, actions: Actions, client_ip: str, job_id: str, frame_id: str, *, body: bool
    ) -> None:
        assert isinstance(self.server, SnapshotServer) and self.server._replay_source is not None
        if not self._require_replay_approver(actions, client_ip, body=body):
            return
        with self.server._replay_source.open_browser_frame(job_id, frame_id) as frame:
            if frame is None:
                self._json(404, {"error": "not-found"}, body=body)
                return
            self._stream(frame.handle, frame.size, "image/jpeg", BROWSER_FRAME_HEADERS, body=body)

    def _ask(self, actions: Actions) -> None:
        query = urllib.parse.parse_qs(urlsplit(self.path).query)
        repos, ids = query.get("repo", []), query.get("id", [])
        try:
            if len(repos) != 1 or REPO.fullmatch(repos[0]) is None:
                raise ApiError(400, "bad-repo")
            if len(ids) != 1 or COMMENT_ID.fullmatch(ids[0]) is None:
                raise ApiError(400, "bad-id")
            repo, comment_id = repos[0], ids[0]
            session = self._session(actions)
            require_approver(actions, session)
            source = self.server.source  # type: ignore[attr-defined]
            if not (snapshot_names_comment(read_status(source), repo, comment_id)
                    or records_name_verdict(read_ticket_records(source), repo, comment_id)):
                raise ApiError(404, "not-in-snapshot")
            ask = actions.asks.read(
                session.session_id, repo, comment_id,
                lambda: read_ask(comment_id, actions.comment(session, repo, comment_id)))
        except ApiError as exc:
            self._json(exc.status, exc.body, self._ended_session_cookies(actions, exc))
            return
        self._json(200, ask._asdict())

    def _signin_status(self, actions: Actions, relay: RelayDir) -> None:
        query = urllib.parse.parse_qs(urlsplit(self.path).query)
        rid = query.get("id", [""])[0]
        try:
            session = self._session(actions)
            attempt = self.server.signins.find(rid, session.session_id)  # type: ignore[attr-defined]
        except ApiError as exc:
            self._json(exc.status, exc.body)
            return
        sanitized = sanitized_signin_view(attempt.harness, relay.read_view(rid))
        if sanitized.get("result") is not None:
            self.server.signins.mark_finished(rid)  # type: ignore[attr-defined]
        self._json(200, sanitized)

    def _is_https(self) -> bool:
        actions: Actions | None = self.server.actions  # type: ignore[attr-defined]
        if actions is not None and actions.config.https:
            return True
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return proto == "https"

    def _read_json(self) -> dict:
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ApiError(403, "content-type")
        host = self.headers.get("Host", "")
        scheme = "https" if self._is_https() else "http"
        if not host or self.headers.get("Origin") != f"{scheme}://{host}":
            raise ApiError(403, "origin")
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > MAX_REQUEST:
            raise ApiError(400, "bad-length")
        try:
            payload = json.loads(self.rfile.read(int(length)) or b"{}")
        except ValueError:
            raise ApiError(400, "bad-json") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "bad-json")
        return payload

    def _session(self, actions: Actions, *, renew: bool = True) -> Session:
        session = self._current(actions, renew=renew)
        if session is None:
            raise ApiError(401, "no-session")
        sent = self.headers.get("X-Factory-CSRF", "")
        if not secrets.compare_digest(sent.encode(), session.csrf.encode()):
            raise ApiError(403, "csrf")
        return session

    def _cookies(self, name: str) -> list[str]:
        """Every value sent under the name. A browser sends a stale cookie
        from another path beside the live one, in either order."""
        found: dict[str, None] = {}
        for header in self.headers.get_all("Cookie") or []:
            for part in header.split(";"):
                key, _, value = part.strip().partition("=")
                if key == name and value:
                    found[value] = None
        return list(found)[:MAX_SENT_COOKIES]

    def _signin(self, actions: Actions, session: Session | None, payload: dict):
        flow_id, grant = actions.start_flow()
        return 200, grant, [cookie("factory_flow", flow_id, int(grant["expires_in"]), secure=self._is_https())]

    def _signin_poll(self, actions: Actions, session: Session | None, payload: dict):
        state, signed, cookie_value = actions.poll_flow(
            actions.known_flow(self._cookies("factory_flow")),
            previous_cookies=self._cookies("factory_session"),
        )
        if state == "pending":
            return 200, {"state": state}, []
        secure = self._is_https()
        session_path = "/" if actions.config.require_auth_reads else "/api"
        cookies = [cookie("factory_flow", "", 0, secure=secure)]
        if signed is None or cookie_value is None:
            return 200, {"state": state}, cookies
        cookies += self._cleared_session_cookies(keep=session_path)
        cookies.append(
            cookie(
                "factory_session",
                cookie_value,
                actions.config.session_seconds,
                secure=secure,
                path=session_path,
            )
        )
        return 200, {"state": state, "login": signed.login, "csrf": signed.csrf}, cookies

    def _signout(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        if payload.get("all") is True:
            actions.sign_out(all_sessions=True)
            return 200, {}, self._cleared_session_cookies()
        client = self._action_client()
        for raw_cookie in self._cookies("factory_session"):
            presented = actions.lookup_no_renew(raw_cookie, client)
            if presented is not None:
                actions.sign_out(presented.session_id)
        actions.sign_out(session.session_id)
        return 200, {}, self._cleared_session_cookies()

    def _comment(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        target = parse_target(payload, str(payload.get("kind")), "number")
        body = payload.get("body")
        if not isinstance(body, str) or not body.strip() or len(body) > MAX_COMMENT:
            raise ApiError(400, "bad-body")
        if REFUSED_FIRST_LINE.match(body.lstrip().splitlines()[0]):
            raise ApiError(400, "reserved-body")
        snapshot_row(self.server.source, target)  # type: ignore[attr-defined]
        return 201, {"url": actions.post_as_approver(session, target, body)}, []

    def _head(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        target = parse_target(payload, "pull", "pr")
        snapshot_row(self.server.source, target)  # type: ignore[attr-defined]
        return 200, {"head": actions.head(session, target)}, []

    def _ok(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        target = parse_target(payload, "pull", "pr")
        seen = payload.get("head")
        if not isinstance(seen, str) or SHA.fullmatch(seen) is None:
            raise ApiError(400, "bad-head")
        row = snapshot_row(self.server.source, target)  # type: ignore[attr-defined]
        wait = row.get("wait") if isinstance(row.get("wait"), dict) else {}
        if row.get("state") != "awaiting-ok" and wait.get("why") not in (
            "awaiting-ok",
            "visual-qa-review",
        ):
            raise ApiError(409, "not-awaiting-ok")
        current = actions.head(session, target)
        if current != seen:
            raise ApiError(409, "head-changed", head=current)
        return 201, {"url": actions.post_as_approver(session, target, f"/ok {seen}")}, []

    def _act(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        at = clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = {"at": at, "login": session.login,
                 **{key: _audit_value(payload.get(key)) for key in AUDIT_FIELDS}}
        audit: Audit = self.server.audit  # type: ignore[attr-defined]
        try:
            outcome = self._post_act(actions, session, payload)
        except ApiError as exc:
            status = {"github_status": exc.body["github_status"]} if "github_status" in exc.body else {}
            audit.append({**entry, "result": exc.body["error"], **status, "url": None})
            raise
        if outcome.result == "spooled":
            audit.append({**entry, "result": "spooled", "url": None, "request_id": outcome.body["id"]})
        else:
            audit.append({**entry, "result": "posted", "url": outcome.body["url"]})
        if (spool := self.server.spool) is not None:
            spool.nudge(*outcome.key, at)
        return outcome.status, outcome.body, []

    def _steer(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None and isinstance(self.server, SnapshotServer) and self.server.steer
        steer = self.server.steer
        job_id = STEER_PATH.fullmatch(urlsplit(self.path).path)[1]
        op, pin = payload.get("op"), payload.get("pin_to_pr")
        at = clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = {"at": at, "login": session.login, "route": "steer",
                 "job_id": job_id if steer.lib.VALIDATORS["job_id"](job_id) else None,
                 "op": op if isinstance(op, str) and op in steer.lib.OPS else None,
                 "pin_to_pr": pin if type(pin) is bool else None}
        audit = self.server.audit
        assert audit is not None
        try:
            request, row = self._steer_request(actions, steer, session, job_id, payload)
            pin, cookies = self._pin(actions, session, request, row) if request.pin_to_pr else (None, [])
        except ApiError as exc:
            audit.append({**entry, "result": exc.body["error"]})
            raise
        except Exception:
            audit.append({**entry, "result": "internal"})
            raise
        answer, audited = pin_fields(pin)
        audit.append({**entry, "result": "queued", "request_id": request.id, **audited})
        body = {"id": request.id, "job_id": job_id, "op": request.op, "status": "queued", **answer}
        return 202, body, cookies

    def _pin(self, actions: Actions, session: Session, request: SteerRequest,
             row: dict) -> tuple[Pin, list[str]]:
        if request.text is None or not request.text.strip():
            return Pin(False, error="no-text"), []
        target = comment_target(row)
        if target is None:
            return Pin(False, error="no-target"), []
        note = format_steer_note(request.op, request.job_id, session.login, request.text)
        try:
            return Pin(True, url=actions.post_as_approver(session, target, note)), []
        except ApiError as exc:
            pin = Pin(False, error=exc.body["error"], github_status=exc.github_status or None,
                      retry=exc.body.get("retry") is True)
            return pin, self._ended_session_cookies(actions, exc)

    def _steer_request(self, actions: Actions, steer: SteerSpool, session: Session, job_id: str,
                       payload: dict) -> tuple[SteerRequest, dict]:
        require_approver(actions, session)
        if not steer.lib.VALIDATORS["job_id"](job_id):
            raise ApiError(400, "bad-job-id")
        if not set(payload) <= {"op", "text", "pin_to_pr"}:
            raise ApiError(400, "bad-keys")
        op = payload.get("op")
        if not isinstance(op, str) or op not in steer.lib.OPS:
            raise ApiError(400, "bad-op")
        text = payload.get("text")
        if text is not None and not (isinstance(text, str) and len(text) <= steer.lib.MAX_TEXT_CHARS):
            raise ApiError(400, "bad-text")
        blank = text is None or not text.strip()
        if op == "nudge" and blank:
            raise ApiError(400, "bad-text")
        if not blank and REFUSED_FIRST_LINE.match(text.lstrip().splitlines()[0]):
            raise ApiError(400, "reserved-body")
        pin = payload.get("pin_to_pr", False)
        if type(pin) is not bool:
            raise ApiError(400, "bad-pin")
        assert isinstance(self.server, SnapshotServer)
        row = running_job(read_status(self.server.source), job_id)
        try:
            request = steer.lib.new_request(job_id, op, session.login, text=text, pin_to_pr=pin)
        except steer.lib.SteerError:
            raise ApiError(400, "bad-request") from None
        steer.enqueue(request)
        return request, row

    def _post_act(self, actions: Actions, session: Session, payload: dict) -> ActOutcome:
        require_approver(actions, session)
        name = payload.get("action")
        spec = ACTIONS.get(name) if isinstance(name, str) else None
        if spec is None:
            raise ApiError(400, "bad-action")
        words = payload.get("words")
        words = "" if words is None else words
        if not isinstance(words, str) or len(words) > MAX_WORDS or not (words.strip() or spec.default):
            raise ApiError(400, "bad-words")
        head = payload.get("head") if spec.head_bound else None
        if spec.head_bound and (not isinstance(head, str) or SHA.fullmatch(head) is None):
            raise ApiError(400, "bad-head")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        row = ticket_row(status, payload.get("repo"), payload.get("ticket_id"))
        wait = row.get("wait") if isinstance(row.get("wait"), dict) else {}
        if row.get("state") != payload.get("expect_state") or wait.get("why") != payload.get(
            "expect_why"
        ):
            raise ApiError(409, "changed")
        if "expect_comment_id" in payload or spec.stop_bound:
            expected_cid = payload.get("expect_comment_id")
            if expected_cid is None and spec.stop_bound:
                raise ApiError(400, "bad-comment-id")
            if expected_cid is not None and not (
                isinstance(expected_cid, str) and WAIT_COMMENT_ID.fullmatch(expected_cid)
            ):
                raise ApiError(400, "bad-comment-id")
            if wait.get("comment_id") != expected_cid:
                raise ApiError(409, "already-answered")
        listed = row.get("actions")
        if not isinstance(listed, list) or name not in listed:
            raise ApiError(409, "not-applicable")
        target = comment_target(row)
        if (
            target is None and row.get("tracker") == "linear" and LINEAR_KEY.fullmatch(row["ticket_id"])
            and not spec.head_bound and not spec.stop_bound and (spool := self.server.spool) is not None
        ):
            body = _act_body(spec, row, wait, words, head, None)
            if len(body) > MAX_COMMENT:
                raise ApiError(400, "too-large")
            cid = wait.get("comment_id")
            request = {
                "id": secrets.token_urlsafe(16),
                "actor": session.login,
                "target": "linear-act",
                "repo": row["repo"],
                "ticket_id": row["ticket_id"],
                "action": name,
                "expect_state": row["state"],
                "expect_why": wait.get("why"),
                "expect_comment_id": cid if isinstance(cid, str) and WAIT_COMMENT_ID.fullmatch(cid) else None,
                "body": body,
            }
            spool.submit(request, applied_ids(status), MAX_REQUEST_BYTES)
            return ActOutcome("spooled", 202, {"id": request["id"]}, (row["repo"], row["ticket_id"]))
        if target is None or (spec.head_bound and target.kind != "pull"):
            raise ApiError(409, "no-target")
        if spec.head_bound:
            current = actions.head(session, target)
            if current != head:
                raise ApiError(409, "head-changed", head=current)
        url = actions.post_as_approver(session, target, _act_body(spec, row, wait, words, head, target.number))
        return ActOutcome("posted", 201, {"url": url}, (row["repo"], row["ticket_id"]))

    def _label(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        at = clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = {"at": at, "login": session.login, "op": _audit_value(payload.get("op")),
                 "ref": _audit_value(payload.get("ref")), "label": None}
        audit: Audit = self.server.audit  # type: ignore[attr-defined]
        outcome: dict = {"result": "internal"}
        try:
            result = self._apply_label(actions, session, payload, entry)
            outcome = {"result": result}
        except ApiError as exc:
            status = {"github_status": exc.body["github_status"]} if "github_status" in exc.body else {}
            outcome = {"result": exc.body["error"], **status}
            raise
        finally:
            audit.append({**entry, **outcome})
        return (201 if result == "labelled" else 200), {"result": result, "label": entry["label"]}, []

    def _apply_label(self, actions: Actions, session: Session, payload: dict, entry: dict) -> str:
        require_approver(actions, session)
        op = payload.get("op")
        resolver = LABEL_OPS.get(op) if isinstance(op, str) else None
        if resolver is None:
            raise ApiError(400, "bad-op")
        repo, number = parse_label_ref(payload.get("ref"))
        assert isinstance(self.server, SnapshotServer)
        status = read_status(self.server.source)
        plan = resolver(status, session.login, repo, number, entry)
        return actions.apply_label(session, plan)

    def _label_state(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        require_approver(actions, session)
        repo, number = parse_label_ref(payload.get("ref"))
        assert isinstance(self.server, SnapshotServer)
        status = read_status(self.server.source)
        plan = resolve_hold(status, session.login, repo, number, add=True)
        return 200, {"on": actions.label_state(session, plan), "label": plan.label}, []

    def _settings(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        require_approver(actions, session)
        if payload.get("target") == "account":
            return self._account_settings(session, payload)
        if payload.get("target") == "job":
            return self._job_settings(session, payload)
        if payload.get("target") == "owner":
            return self._owner_settings(session, payload)
        if payload.get("target") == "routing":
            return self._routing_settings(session, payload)
        if payload.get("target") == "venue":
            return self._venue_settings(session, payload)
        if payload.get("target") == "intake":
            return self._intake_settings(session, payload)
        if payload.get("target") == "orch":
            return self._orch_settings(session, payload)
        if payload.get("target") in ("restart", "update-code", "bootstrap"):
            return self._device_request(session, payload)
        field = payload.get("field")
        valid = FIELDS.get(field) if isinstance(field, str) else None
        if valid is None:
            raise ApiError(400, "bad-field")
        expect, value = payload.get("expect"), payload.get("value")
        if not (valid(expect) and valid(value)):
            raise ApiError(400, "bad-value")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        row = device_row(status, payload.get("device"))
        if row.get(field) != expect:
            raise ApiError(409, "changed")
        request = {
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
            "device": row["name"],
            "field": field,
            "expect": expect,
            "value": value,
        }
        self.server.spool.submit(request, applied_ids(status))  # type: ignore[attr-defined]
        return 202, {"id": request["id"]}, []

    def _account_settings(self, session: Session, payload: dict):
        op = payload.get("op")
        if not isinstance(op, str) or op not in ACCOUNT_OPS:
            raise ApiError(400, "bad-op")
        required = {"target", "op", "account"} | ACCOUNT_OPS[op]
        allowed = required | ACCOUNT_ADD_OPTIONAL_KEYS if op == "add" else required
        if not (required <= set(payload) <= allowed):
            raise ApiError(400, "bad-keys")
        name, field = payload["account"], payload.get("field")
        if not isinstance(name, str) or ACCOUNT_ID.fullmatch(name) is None:
            raise ApiError(400, "bad-value")
        if op == "set" and (not isinstance(field, str) or field not in ACCOUNT_FIELDS):
            raise ApiError(400, "bad-field")
        if not ACCOUNT_SHAPES[op](payload):
            raise ApiError(400, "bad-value")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        row = account_row(status, name)
        if row is None and op != "add":
            raise ApiError(404, "not-in-snapshot")
        if op in ("add", "set", "remove"):
            if name in DEFAULT_ACCOUNT_IDS or (row or {}).get("read_only") is not None or (
                op == "add" and payload["harness"] == "external"
            ):
                raise ApiError(403, "read-only")
        elif (row or {}).get("read_only") == "external" or (row or {}).get("harness") == "external":
            raise ApiError(403, "read-only")
        for device in ACCOUNT_DEVICES[op](payload):
            device_row(status, device)
        view = account_view(row) if row is not None else {}
        if "device" in payload and payload["device"] not in view["signed_in_on"]:
            raise ApiError(404, "not-in-snapshot")
        if op == "add" and row is not None:
            raise ApiError(409, "exists")
        claimed = {field: payload["expect"]} if op == "set" else payload.get("expect", {})
        if any(view[key] != (frozenset(value) if isinstance(value, list) else value)
               for key, value in claimed.items()):
            raise ApiError(409, "changed")
        request = {
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
            **payload,
        }
        self.server.spool.submit(request, applied_ids(status))  # type: ignore[attr-defined]
        return 202, {"id": request["id"]}, []

    def _job_settings(self, session: Session, payload: dict):
        if set(payload) != {"target", "op", "job_id"}:
            raise ApiError(400, "bad-keys")
        if payload["op"] != "stop":
            raise ApiError(400, "bad-op")
        job_id = payload["job_id"]
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ApiError(400, "bad-job-id")
        assert isinstance(self.server, SnapshotServer)
        status = read_status(self.server.source)
        parts = [job_id[:16], job_id[16:]]
        row = next((row for state in ("running", "queued") for row in _listed(status, state)
                    if isinstance(row, dict) and row.get("job_parts") == parts), None)
        if row is None:
            raise ApiError(409, "too-late")
        if row.get("stoppable") is not True:
            raise ApiError(409, "not-stoppable")
        request = {
            **payload,
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
        }
        self.server.spool.submit(request, applied_ids(status))
        return 202, {"id": request["id"]}, []

    def _owner_settings(self, session: Session, payload: dict):
        if "op" not in payload:
            raise ApiError(400, "bad-keys")
        op = payload["op"]
        if op not in OWNER_OPS:
            raise ApiError(400, "bad-op")
        if op == "fault":
            required, optional = {"target", "op", "fault"}, {"device"}
        else:
            required = {"target", "op"} | (OWNER_ITEM_KEYS if op == "pass" else {"items"})
            optional = {"note"}
        if not required <= payload.keys() <= required | optional:
            raise ApiError(400, "bad-keys")
        note = payload.get("note", "")
        if not _is_utf8_string(note) or len(note) > OWNER_NOTE_LIMIT:
            raise ApiError(400, "bad-note")
        assert isinstance(self.server, SnapshotServer)
        status = read_status(self.server.source)
        if op == "fault":
            fields = owner_fault(status, payload)
        elif op == "pass":
            item = {key: payload[key] for key in OWNER_ITEM_KEYS}
            fields = owner_item(status, item, "approver")
        else:
            items = payload["items"]
            if not isinstance(items, list) or not items:
                raise ApiError(400, "bad-items")
            checked = [owner_item(status, item, "driver") for item in items]
            identities = {
                (item["repo"].casefold(), item["ticket_id"], item["subject"]) for item in checked
            }
            if len(identities) != len(checked):
                raise ApiError(400, "bad-items")
            fields = {"items": checked}
        request = {
            "target": "owner", "op": op, **fields,
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
        }
        if "note" in payload:
            request["note"] = note
        self.server.spool.submit(request, applied_ids(status), MAX_REQUEST_BYTES)
        return 202, {"id": request["id"], "requested_at": request["requested_at"]}, []

    def _routing_settings(self, session: Session, payload: dict):
        op = payload.get("op")
        if not isinstance(op, str) or op not in ROUTING_OPS:
            raise ApiError(400, "bad-op")
        required = ROUTING_OP_KEYS[op]
        allowed = required | ROUTING_MIX_KEYS if op == "save" else required
        if not required <= set(payload) <= allowed:
            raise ApiError(400, "bad-keys")
        if op in ("add-model", "remove-model"):
            model = payload["model"]
            if not isinstance(model, str) or ROUTING_MODEL_TOKEN.fullmatch(model) is None:
                raise ApiError(400, "bad-model")
            if (fault := _routing_model_family_fault(payload["harness"], model)) is not None:
                raise ApiError(400, fault)
        else:
            expect = payload["expect"]
            if not _is_routing_version(expect) or (
                op == "save" and not (
                    _is_routing_shape(payload["value"])
                    or (payload["value"] is None and isinstance(payload.get("pools"), dict) and payload["pools"])
                )
            ):
                raise ApiError(400, "bad-value")
            if op == "save" and (fault := _routing_mix_fault(payload)) is not None:
                raise ApiError(400, fault)
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        if op not in ("add-model", "remove-model"):
            editor = status.get("routing_editor")
            if not isinstance(editor, dict) or "version" not in editor or not _is_routing_version(
                editor["version"]
            ):
                raise ApiError(404, "not-in-snapshot")
            if type(expect) is not type(editor["version"]) or expect != editor["version"]:
                raise ApiError(409, "changed")
        request = {
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
            **payload,
        }
        self.server.spool.submit(request, applied_ids(status), MAX_REQUEST_BYTES)
        return 202, {"id": request["id"]}, []

    def _venue_settings(self, session: Session, payload: dict):
        op = payload.get("op")
        if not isinstance(op, str) or op not in VENUE_OPS:
            raise ApiError(400, "bad-op")
        if set(payload) != VENUE_OP_KEYS[op]:
            raise ApiError(400, "bad-keys")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        editor = status.get("venue_editor")
        if not isinstance(editor, dict) or "version" not in editor or not _is_routing_version(
            editor["version"]
        ):
            raise ApiError(404, "not-in-snapshot")
        if op == "ticket-override":
            repo = payload["repo"]
            ticket_id = payload["ticket_id"]
            override = payload["override"]
            if not isinstance(repo, str) or ".." in repo or VENUE_REPO_RE.fullmatch(repo) is None:
                raise ApiError(400, "bad-repo")
            if isinstance(ticket_id, bool) or not isinstance(ticket_id, (str, int)):
                raise ApiError(400, "bad-ticket")
            ticket_str = str(ticket_id).strip()
            if VENUE_TICKET_RE.fullmatch(ticket_str) is None:
                raise ApiError(400, "bad-ticket")
            if not isinstance(override, str) or override not in VENUE_OVERRIDES:
                raise ApiError(400, "unknown-override")
            request = {
                "id": secrets.token_urlsafe(16),
                "actor": session.login,
                "target": "venue",
                "op": "ticket-override",
                "repo": repo.lower(),
                "ticket_id": ticket_str,
                "override": override,
            }
        else:
            expect = payload["expect"]
            if not _is_routing_version(expect):
                raise ApiError(400, "bad-value")
            if op == "save" and (fault := _venue_value_fault(payload["value"])) is not None:
                raise ApiError(400, fault)
            if type(expect) is not type(editor["version"]) or expect != editor["version"]:
                raise ApiError(409, "changed")
            request = {
                "id": secrets.token_urlsafe(16),
                "actor": session.login,
                **payload,
            }
        self.server.spool.submit(request, applied_ids(status), MAX_REQUEST_BYTES)
        return 202, {"id": request["id"]}, []

    def _intake_settings(self, session: Session, payload: dict):
        if set(payload) != {"target", "expect", "value"}:
            raise ApiError(400, "bad-keys")
        expect, value = payload["expect"], payload["value"]
        if type(expect) is not bool or type(value) is not bool:
            raise ApiError(400, "bad-value")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        shown = status.get("intake")
        if not isinstance(shown, dict) or type(shown.get("paused")) is not bool:
            raise ApiError(404, "not-in-snapshot")
        if shown["paused"] != expect:
            raise ApiError(409, "changed")
        request = {
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
            **payload,
        }
        self.server.spool.submit(request, applied_ids(status))  # type: ignore[attr-defined]
        return 202, {"id": request["id"]}, []

    def _orch_settings(self, session: Session, payload: dict):
        if set(payload) != {"target", "field", "expect", "value", "config"}:
            raise ApiError(400, "bad-keys")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        shown = status.get("orch_settings")
        rows = shown.get("fields") if isinstance(shown, dict) else None
        if not isinstance(rows, list):
            raise ApiError(404, "not-in-snapshot")
        row = next((item for item in rows if item["field"] == payload["field"]), None)
        if row is None:
            raise ApiError(400, "bad-field")
        value = payload["value"]
        if type(value) is not int or value not in range(row["min"], row["max"] + 1, row["step"]):
            raise ApiError(400, "bad-value")
        expect, now = payload["expect"], row["value"]
        if payload["config"] != shown["config"] or type(expect) is not type(now) or expect != now:
            raise ApiError(409, "changed", now="not set" if now is None else now)
        request = {
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
            **payload,
        }
        self.server.spool.submit(request, applied_ids(status))  # type: ignore[attr-defined]
        return 202, {"id": request["id"]}, []

    def _device_request(self, session: Session, payload: dict):
        restart = payload["target"] == "restart"
        if set(payload) != ({"target", "device", "component"} if restart else {"target", "device"}):
            raise ApiError(400, "bad-keys")
        component = payload.get("component")
        if restart and not (isinstance(component, str) and RESTART_COMPONENT.fullmatch(component)):
            raise ApiError(400, "bad-value")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        row = device_row(status, payload["device"])
        request = {
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
            **payload,
            "device": row["name"],
        }
        self.server.spool.submit(request, applied_ids(status))  # type: ignore[attr-defined]
        return 202, {"id": request["id"]}, []

    def _account_signin(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        require_approver(actions, session)
        if set(payload) != {"account", "device"}:
            raise ApiError(400, "bad-keys")
        name, device = payload["account"], payload["device"]
        if not isinstance(name, str) or ACCOUNT_ID.fullmatch(name) is None or not isinstance(
            device, str
        ):
            raise ApiError(400, "bad-value")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        row = account_row(status, name)
        if row is None or device not in account_view(row)["signed_in_on"]:
            raise ApiError(404, "not-in-snapshot")
        if row.get("read_only") == "external" or row.get("harness") == "external":
            raise ApiError(403, "read-only")
        harness = row.get("harness")
        if not isinstance(harness, str) or harness not in SIGNIN_URLS:
            raise ApiError(403, "no-signin")
        running = row.get("running")
        if any(isinstance(job, dict) and job.get("device") == device
               for job in (running if isinstance(running, list) else [])):
            raise ApiError(409, "running-job")
        request = {
            "id": secrets.token_urlsafe(16),
            "actor": session.login,
            "target": "account",
            "op": "signin",
            "account": name,
            "device": device,
        }
        self.server.spool.submit(request, applied_ids(status))  # type: ignore[attr-defined]
        self.server.signins.add(request["id"], session.session_id, harness)  # type: ignore[attr-defined]
        return 202, {"id": request["id"]}, []

    def _signin_code(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        if set(payload) != {"id", "code"}:
            raise ApiError(400, "bad-keys")
        rid, code = payload["id"], payload["code"]
        attempt = self.server.signins.find(rid, session.session_id)  # type: ignore[attr-defined]
        if attempt.harness == "codex":
            raise ApiError(409, "no-code")
        code = code.strip() if isinstance(code, str) else ""
        if PASTE_CODE.fullmatch(code) is None:
            raise ApiError(400, "bad-code")
        relay: RelayDir = self.server.relay  # type: ignore[attr-defined]
        self.server.signins.use_code(  # type: ignore[attr-defined]
            attempt, lambda: relay.write(rid, "code", code.encode()))
        return 202, {}, []

    def _signin_callback(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        if set(payload) != {"id", "url"}:
            raise ApiError(400, "bad-keys")
        rid, url = payload["id"], payload["url"]
        attempt = self.server.signins.find(rid, session.session_id)  # type: ignore[attr-defined]
        if attempt.harness not in ("gemini",):
            raise ApiError(409, "no-callback")
        text = url.strip() if isinstance(url, str) else ""
        matched = CALLBACK_URL.fullmatch(text)
        if matched is None or "#" in text or not (1024 <= int(matched.group(1)) <= 65535):
            raise ApiError(400, "bad-callback")
        relay: RelayDir = self.server.relay  # type: ignore[attr-defined]
        self.server.signins.use_code(  # type: ignore[attr-defined]
            attempt, lambda: relay.write(rid, "callback", text.encode("ascii")))
        return 202, {}, []

    def _account_secret(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        require_approver(actions, session)
        if not ({"account", "secret"} <= set(payload) <= {"account", "secret", "device"}):
            raise ApiError(400, "bad-keys")
        name, secret = payload["account"], payload["secret"]
        device = payload.get("device", "*")
        if (
            not isinstance(name, str)
            or ACCOUNT_ID.fullmatch(name) is None
            or not isinstance(secret, str)
            or not isinstance(device, str)
            or not device
        ):
            raise ApiError(400, "bad-value")
        cleaned = secret.strip()
        if not cleaned or len(cleaned.encode("utf-8")) > 4096 or any(ord(c) < 0x20 or ord(c) == 0x7F for c in cleaned):
            raise ApiError(400, "bad-secret")
        status = read_status(self.server.source)  # type: ignore[attr-defined]
        row = account_row(status, name)
        if row is None:
            raise ApiError(404, "not-in-snapshot")
        if device != "*" and device not in account_view(row)["signed_in_on"]:
            raise ApiError(404, "not-in-snapshot")
        if row.get("read_only") == "external" or row.get("harness") == "external":
            raise ApiError(403, "read-only")
        rid = secrets.token_urlsafe(16)
        relay: RelayDir = self.server.relay  # type: ignore[attr-defined]
        try:
            written = relay.write(rid, "secret", cleaned.encode("utf-8"))
        except OSError:
            written = False
        if not written:
            raise ApiError(500, "relay")
        request = {
            "id": rid,
            "actor": session.login,
            "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "target": "account",
            "op": "push-secret",
            "account": name,
            "device": device,
        }
        self.server.spool.submit(request, applied_ids(status))  # type: ignore[attr-defined]
        return 202, {"id": rid}, []

    def _signin_cancel(self, actions: Actions, session: Session | None, payload: dict):
        assert session is not None
        if set(payload) != {"id"}:
            raise ApiError(400, "bad-keys")
        self.server.signins.find(payload["id"], session.session_id)  # type: ignore[attr-defined]
        try:
            self.server.relay.write(payload["id"], "cancel", b"")  # type: ignore[attr-defined]
        except OSError:
            raise ApiError(500, "relay") from None
        return 202, {}, []

    def _json(self, code: int, payload: dict, cookies: list[str] | None = None, *, body: bool = True) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        for value in [*self._renewal_cookies, *(cookies or [])]:
            self.send_header("Set-Cookie", value)
        self.end_headers()
        if body:
            self.wfile.write(data)

    def _serve(self, *, body: bool) -> None:
        try:
            self._serve_path(body=body)
        except SnapshotUnavailable:
            self._send(503, UNAVAILABLE, "application/json", body=body)

    def _serve_path(self, *, body: bool) -> None:
        path = urlsplit(self.path).path
        # The 401 sign-in screen loads /auth.js under script-src 'self',
        # so auth.js is served even before a session exists (both /auth.js and /static/auth.js).
        if path in ("/auth.js", "/static/auth.js"):
            self._serve_static("auth.js", body=body)
            return
        target = REDIRECTS.get(path)
        if target is not None:
            query = urlsplit(self.path).query
            location = f"{target}?{query}" if query else target
            self._send_head(301, "text/plain; charset=utf-8", 0, {**SECURITY_HEADERS, "Location": location})
            return
        actions: Actions | None = self.server.actions  # type: ignore[attr-defined]
        if (
            actions is not None
            and actions.config.require_auth_reads
            and self._current(actions) is None
        ):
            if path in JSON_READS or path.startswith(QA_RUNS) or path in STATIC_ROUTES:
                self._json(401, {"error": "no-session"})
                return
            if path in ROUTES:
                self._send(401, _AUTH_REQUIRED_HTML, "text/html; charset=utf-8", body=body)
                return
        if path.startswith(QA_RUNS):
            self._serve_qa(path, body=body)
            return
        static_name = STATIC_ROUTES.get(path)
        if static_name is not None:
            self._serve_static(static_name, body=body)
            return
        name = ROUTES.get(path)
        data = self.server.source.read(name) if name else None  # type: ignore[attr-defined]
        if name is None or data is None:
            self._send(404, b"not found\n", "text/plain; charset=utf-8", body=body)
            return
        if path in JSON_READS:
            self._send_packed(name, data, CONTENT_TYPES[name], {}, tagged=name == "status.json", body=body)
            return
        self._send(200, data, CONTENT_TYPES[name], body=body)

    def _serve_static(self, name: str, *, body: bool) -> None:
        data = self.server.source.read(name)  # type: ignore[attr-defined]
        if data is None:
            self._send(404, b"not found\n", "text/plain; charset=utf-8", body=body)
            return
        headers = {"Cache-Control": "private, no-cache"}
        self._send_packed(name, data, STATIC_CONTENT_TYPES[name], headers, tagged=True, body=body)

    def _send_packed(
        self, name: str, data: bytes, content_type: str, extra: dict[str, str], *, tagged: bool, body: bool
    ) -> None:
        headers = {**SECURITY_HEADERS, "Vary": "Accept-Encoding", **extra}
        if tagged:
            # Weak, because the body has a plain and a gzip form.
            headers["ETag"] = etag = f'W/"{hashlib.sha256(data).hexdigest()[:32]}"'
            if etag_matches(",".join(self.headers.get_all("If-None-Match") or ()), etag):
                self._send_head(304, content_type, None, headers)
                return
        if accepts_gzip(",".join(self.headers.get_all("Accept-Encoding") or ())):
            data = self.server.packed.read(name, data)  # type: ignore[attr-defined]
            headers["Content-Encoding"] = "gzip"
        self._send(200, data, content_type, body=body, headers=headers)

    def _serve_qa(self, path: str, *, body: bool) -> None:
        route = qa_route(path)
        evidence: DirectEvidence | None = self.server.evidence  # type: ignore[attr-defined]
        if route is not None and evidence is not None:
            qa_evidence = evidence.lib
            with evidence.serve(route) as result:
                match result:
                    case qa_evidence.QaPage(html=html):
                        data = html.encode()
                        self._send_head(200, "text/html; charset=utf-8", len(data), QA_HEADERS)
                        if body:
                            self.wfile.write(data)
                    case qa_evidence.QaFile(handle=handle, size=size):
                        self._stream(handle, size, route.content_type, route.headers, body=body)
                    case qa_evidence.QaMissing(what="run"):
                        page = qa_evidence.missing_page(route.run_id).encode()
                        self._send_head(404, "text/html; charset=utf-8", len(page), QA_HEADERS)
                        if body:
                            self.wfile.write(page)
                    case qa_evidence.QaMissing():
                        self._send(404, b"not found\n", "text/plain; charset=utf-8", body=body)
                    case qa_evidence.QaUnavailable():
                        raise SnapshotUnavailable(result.what)
            return
        fd = open_under(self.server.root_fd, route.parts) if route else None  # type: ignore[attr-defined]
        if route is None or fd is None:
            self._send(404, b"not found\n", "text/plain; charset=utf-8", body=body)
            return
        with os.fdopen(fd, "rb") as handle:
            self._stream(handle, os.fstat(handle.fileno()).st_size, route.content_type, route.headers, body=body)

    def _stream(
        self, handle: BinaryIO, size: int, content_type: str, headers: dict[str, str], *, body: bool
    ) -> None:
        self._send_head(200, content_type, size, headers)
        remaining = size
        while body and remaining > 0 and (chunk := handle.read(min(QA_CHUNK, remaining))):
            self.wfile.write(chunk)
            remaining -= len(chunk)

    def _send(
        self, code: int, data: bytes, content_type: str, *, body: bool, headers: dict[str, str] = SECURITY_HEADERS
    ) -> None:
        self._send_head(code, content_type, len(data), headers)
        if body:
            self.wfile.write(data)

    def _send_head(self, code: int, content_type: str, length: int | None, headers: dict[str, str]) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        for key, value in headers.items():
            self.send_header(key, value)
        for value in self._renewal_cookies:
            self.send_header("Set-Cookie", value)
        self.end_headers()


POST_ROUTES = {
    "/api/signin": (SnapshotHandler._signin, False),
    "/api/signin/poll": (SnapshotHandler._signin_poll, False),
    "/api/signout": (SnapshotHandler._signout, True),
    "/api/comment": (SnapshotHandler._comment, True),
    "/api/head": (SnapshotHandler._head, True),
    "/api/ok": (SnapshotHandler._ok, True),
    "/api/label/state": (SnapshotHandler._label_state, True),
}
SETTINGS_ROUTES = {"/api/settings": (SnapshotHandler._settings, True)}
ACT_ROUTES = {
    "/api/act": (SnapshotHandler._act, True),
    "/api/label": (SnapshotHandler._label, True),
}
SIGNIN_ROUTES = {
    "/api/accounts/signin": (SnapshotHandler._account_signin, True),
    "/api/accounts/signin/code": (SnapshotHandler._signin_code, True),
    "/api/accounts/signin/callback": (SnapshotHandler._signin_callback, True),
    "/api/accounts/signin/cancel": (SnapshotHandler._signin_cancel, True),
    "/api/accounts/secret": (SnapshotHandler._account_secret, True),
}


def accepts_gzip(header: str) -> bool:
    for part in header.lower().split(","):
        coding, *parameters = (piece.strip() for piece in part.split(";"))
        if coding in ("gzip", "x-gzip"):
            return not any(re.fullmatch(r"q\s*=\s*0(\.0*)?", piece) for piece in parameters)
    return False


def etag_matches(header: str, etag: str) -> bool:
    return any(tag.strip().removeprefix("W/") in ("*", etag.removeprefix("W/")) for tag in header.split(","))


PACKED_IDLE_SECONDS = 30.0


class _Packed:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.asked = 0.0
        self.data: bytes | None = None
        self.packed = b""


class PackedReads:
    """The gzip form of each JSON read and static asset, made when first asked for and kept until
    the body changes or nobody has asked for PACKED_IDLE_SECONDS, so a body the
    snapshot has replaced is let go. Each name packs under its own lock: a large
    one never holds up another. A page is never packed: it may carry session
    state, and a compressed secret can be guessed from response sizes."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._held: dict[str, _Packed] = {}

    def read(self, name: str, data: bytes) -> bytes:
        with self._lock:
            now = self._clock()
            self._held = {
                key: item for key, item in self._held.items() if now - item.asked < PACKED_IDLE_SECONDS
            }
            entry = self._held.setdefault(name, _Packed())
            entry.asked = now
        with entry.lock:
            if entry.data != data:
                entry.packed = gzip.compress(data, compresslevel=1, mtime=0)
                entry.data = data
            return entry.packed


class SnapshotServer(ThreadingHTTPServer):
    block_on_close = False

    def __init__(
        self,
        address: tuple[str, int],
        root: Path,
        actions: ActionsConfig | None = None,
        direct: DirectConfig | None = None,
    ):
        self._request_condition = threading.Condition()
        self._reads: set[socket.socket] = set()
        self._mutations: set[socket.socket] = set()
        self.draining = threading.Event()
        self.packed = PackedReads()
        self.root = root
        self.session_store: SessionStore | None = None
        self.actions: Actions | None = None
        self.spool: Spool | None = None
        self.audit: Audit | None = None
        self.relay: RelayDir | None = None
        self.steer: SteerSpool | None = None
        self._replay_source: _ReplaySource | None = None
        self.signins = SignIns()
        self.sweep_stop = threading.Event()
        self.sweeper: threading.Thread | None = None
        self.root_fd = open_root(root)
        try:
            self.checkout = DirectCheckout(direct.factory) if direct else None
            self.source = DirectSource(direct, checkout=self.checkout) if direct else DirSource(self.root_fd)
            if direct is not None and direct.replay_root is not None:
                self._replay_source = _ReplaySource(self.source, direct.replay_root)
            self.evidence = DirectEvidence(direct) if direct and direct.qa_evidence else None
            if actions is not None and actions.session_store is not None:
                self.session_store = SessionStore(actions.session_store)
            if actions is not None:
                self.actions = Actions(actions, store=self.session_store)
            if actions is not None and actions.settings_spool is not None:
                self.spool = Spool(actions.settings_spool)
            if actions is not None and actions.audit is not None:
                self.audit = Audit(actions.audit)
            if actions is not None and actions.signin_relay is not None:
                self.relay = RelayDir(actions.signin_relay)
            if actions is not None and actions.steer_spool is not None:
                self.steer = SteerSpool(actions.steer_spool)
            self.post_routes = {
                **POST_ROUTES,
                **(SETTINGS_ROUTES if self.spool else {}),
                **(ACT_ROUTES if self.audit else {}),
                **(SIGNIN_ROUTES if self.relay else {}),
            }
            super().__init__(address, SnapshotHandler)
        except BaseException:
            self.server_close()
            raise
        if self.relay is not None:
            self.sweeper = threading.Thread(target=self._sweep, args=(self.relay,), daemon=True)
            self.sweeper.start()
        if isinstance(self.source, DirectSource):
            self.source.warm()

    def has_active_signins(self) -> bool:
        return self.signins.has_active(self.relay) or (
            self.actions is not None and self.actions.has_active_flow()
        )

    def _sweep(self, relay: RelayDir) -> None:
        while not self.sweep_stop.wait(SWEEP_SECONDS):
            with contextlib.suppress(OSError):
                relay.sweep(time.time())

    def process_request_thread(self, request: socket.socket, client_address: tuple) -> None:
        with self._request_condition:
            if self.draining.is_set():
                self.shutdown_request(request)
                return
            self._reads.add(request)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._request_condition:
                self._reads.discard(request)
                self._mutations.discard(request)
                self._request_condition.notify_all()

    def admit_mutation(self, request: socket.socket) -> bool:
        with self._request_condition:
            if self.draining.is_set():
                return False
            self._reads.remove(request)
            self._mutations.add(request)
            return True

    def handle_error(self, request: socket.socket, client_address: tuple) -> None:
        if self.draining.is_set() and isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        deadline = time.monotonic() + REQUEST_DRAIN_SECONDS
        with self._request_condition:
            if self.draining.is_set():
                return
            self.draining.set()
            self.sweep_stop.set()
            self._interrupt(self._reads)
            self._request_condition.wait_for(
                lambda: not self._mutations, timeout=deadline - time.monotonic()
            )
            self._interrupt(self._mutations)
            workers_done = not (self._reads or self._mutations)

        cleanup = threading.Thread(target=self._close_resources_after_requests_finish, daemon=True)
        cleanup.start()
        if workers_done:
            cleanup.join(max(0, deadline - time.monotonic()))
        if hasattr(self, "socket"):
            super().server_close()

    @staticmethod
    def _interrupt(requests: set[socket.socket]) -> None:
        for request in requests:
            with contextlib.suppress(OSError):
                request.shutdown(socket.SHUT_RDWR)

    def _close_resources_after_requests_finish(self) -> None:
        with self._request_condition:
            self._request_condition.wait_for(lambda: not (self._reads or self._mutations))
        if isinstance(getattr(self, "source", None), DirectSource):
            self.source.close()
        if self.sweeper is not None:
            self.sweeper.join()
        if self.root_fd >= 0:
            os.close(self.root_fd)
            self.root_fd = -1
        for held in (self.session_store, self.spool, self.audit, self.relay, self.steer, self._replay_source):
            if held is not None:
                held.close()


def make_server(
    host: str,
    port: int,
    root: Path,
    actions: ActionsConfig | None = None,
    direct: DirectConfig | None = None,
) -> SnapshotServer:
    return SnapshotServer((host, port), root, actions, direct)


def main(argv: list[str]) -> int:
    if argv not in ([], ["--check"]):
        print("usage: factory-dashboard-http.py [--check]", file=sys.stderr)
        return 2
    try:
        host, port, root, direct, actions = load_config(dict(os.environ))
        if argv == ["--check"] and direct:
            DirectSource(direct, report=lambda line: None).read("status.json")
        if argv == ["--check"] and direct and direct.qa_evidence:
            DirectEvidence(direct).check_root()
        if argv == ["--check"] and actions and actions.steer_spool:
            SteerSpool(actions.steer_spool).close()
    except (ConfigError, SnapshotUnavailable) as exc:
        print(f"factory-dashboard-http: {exc}", file=sys.stderr)
        return 1
    if argv == ["--check"]:
        suffix = f" with GitHub actions for {actions.approver}" if actions else ""
        if direct:
            suffix += f" and the snapshot built from {direct.db} (TTL {direct.ttl}s)"
        if direct and direct.qa_evidence:
            suffix += f" and QA evidence from {direct.qa_evidence}"
        if actions and actions.settings_spool:
            suffix += f" and settings requests to {actions.settings_spool}"
        if actions and actions.audit:
            suffix += f" and Max's actions audited to {actions.audit}"
        if actions and actions.steer_spool:
            suffix += f" and steer requests to {actions.steer_spool}"
        if actions and actions.signin_relay:
            suffix += f" and account sign-in relayed through {actions.signin_relay}"
        if actions and actions.session_store:
            suffix += (
                f" and sessions persisted in {actions.session_store}"
                f" ({actions.session_seconds // 86400}d)"
            )
        print(f"ok: would serve {root} on {host}:{port}{suffix}")
        return 0
    try:
        server = make_server(host, port, root, actions, direct)
    except ConfigError as exc:
        print(f"factory-dashboard-http: {exc}", file=sys.stderr)
        return 1
    terminating = False
    closed = False
    stop_watcher = threading.Event()
    watcher = None

    def terminate(*_) -> None:
        nonlocal terminating
        if closed:
            raise SystemExit(0)
        if not terminating:
            terminating = True
            threading.Thread(target=server.shutdown).start()

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    if server.checkout is not None:
        watcher = threading.Thread(
            target=server.checkout.watch,
            args=(stop_watcher, server.shutdown),
            kwargs={"busy": server.has_active_signins},
            name="dashboard-checkout",
        )
        watcher.start()
    source = f" and the snapshot from {direct.db}" if direct else ""
    print(f"factory-dashboard-http: serving {root}{source} on {host}:{port}", file=sys.stderr)
    try:
        server.serve_forever()
    finally:
        stop_watcher.set()
        server.server_close()
        if watcher is not None:
            watcher.join()
        closed = True
    if server.checkout is not None and server.checkout.reload_sha and not terminating:
        print(f"factory-dashboard-http: reloading checkout {server.checkout.reload_sha}", file=sys.stderr, flush=True)
        os.execv(sys.executable, [sys.executable, "-I", str(ENTRY_SCRIPT)])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
