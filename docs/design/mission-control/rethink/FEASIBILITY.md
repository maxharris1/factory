# Mission Control rethink: feasibility ledger

30 November 2026. Checked against `maxharris1/factory` main at `b926b3b`, by reading the code that would have to serve each item. The questions in section 5 were answered the same day; the answers are in `STATUS.md`. Three follow-up checks are at the end.

## Bottom line

Nothing on the canvas is physically out of reach. The factory already has a signed-in write path from the page, an audit trail, and most of the data the new screens ask for.

Twelve items could not be built as drawn. All twelve are corrected on the canvas, because each had one right answer (section 3). Four questions are yours to decide (section 5).

Three of the twelve were buttons that were pointless rather than impossible: the factory already does the thing on a timer shorter than the time it takes to find the button. They are replaced with the reason the fault is still there, which is what you need in order to act.

The largest finding runs the other way. Several items tagged "new" already exist inside the factory and only need publishing to the page: the exact question and its options on a stopped review, the model-against-model report, and cost estimates for jobs that report none.

## 1. What the page can do to the factory today

Every control on the canvas has to ride one of these four lanes. They set the honest wording for every button.

| Lane | What travels on it | How fast | Limits |
|---|---|---|---|
| Ticket action (`/api/act`) | A comment posted to GitHub as you, built by the server from a fixed template | Posted at once. The factory acts on its next poll, 3 to 4 minutes observed | Refused while a job is running on that ticket, when the row changed since the page loaded it, or when it was already answered |
| Settings request (`/api/settings`) | A request file. `orch settings apply` reads it inside the self-heal pass | Up to 2 minutes. A change that widens capacity also waits for the poller to adopt it | Refused when `machines.local.yml` sets that field for that device, when the value changed under you, or when it would disable a device holding a job. At most 20 requests pending |
| Sign-in broker | Claude and Codex sign-ins | Picked up within 2 seconds | 2 attempts at once, one per account and device, 15 minute expiry |
| Reads | `status.json`, `tickets.json`, and one server-side GitHub read (`/api/head`) | Push interval. Devices are probed every 60 s, the CI runner pool is cached 60 s | Every string in `status.json` is redacted: links and emails are stripped |

The server never runs anything and never edits `machines.yml`. It writes request files and posts comments. That is why the phone works: every control is an HTTPS request to the same server over the tailnet. Nothing on the canvas needs a terminal. The phone has to be on Tailscale.

## 2. Verdicts

- **Works** — the data or control is on the page today, or is a re-layout of it.
- **Publish** — the factory records or computes it; the snapshot does not carry it yet.
- **Extend** — a new request on an existing lane, using a mechanism the factory already has.
- **Build** — new mechanism inside the factory.
- **Change** — cannot be met as drawn; the design has to move.

### Floor

| Item | Verdict | Evidence and notes |
|---|---|---|
| Line bar: eight stage counts, slowest point | Works | Counted in the browser from ticket states, feeder items and the CI lane (`lib/ci_lane.py`) |
| Working now, CI lane, Headroom, Tape | Works | Current build |
| Waits on you / machine counts | Works | `max_actions.Wait` on each row; health report |
| Waits on the driver count | Publish | `needs_attention` and `driver_inbox` tables |
| Pause intake | Build (small) | No switch exists. Draining every device is not the same: it also stops fix rounds on tickets already in flight. Needs a `feeder paused` flag the feeder reads at the top of its pass, set through the settings lane |

### Inbox

| Item | Verdict | Evidence and notes |
|---|---|---|
| The exact ask, on a stopped review | Publish | The factory writes this itself. `stop_question` in `lib/dispatch/verdict/repeat.py` composes the opening line, the quoted verdict (up to 800 characters), the builder's reply and the options, and posts it. `status.json` already carries that comment's id on every waiting row |
| The exact ask, on an agent's question | Publish | `lib/dispatch/questions.py` already parses each question into text, options, a `Default:` line and a tag: observable, default-able or product |
| Options, each with what it does | Publish + Extend | Names and consequences are constants (`STOP_OPTIONS`). Only *Another round*, *Close* and *Hand off* are buttons today. *Overrule the finding*, *Split*, *Change the criterion* and *Fix round* work today as a typed `/go` that starts with the option's name (`_stop_choice`), so each button is a new action name on `/api/act`, not new machinery |
| "Accept and ship" | Change (done) | No such option. The real one is *Overrule the finding*: it records your decision and queues one review of the current head. No fix, no round spent, and later reviewers are told. It does not ship by itself |
| "Drop the criterion" | Change (done) | The real one is *Change the criterion*, and it needs the new wording from you. Overrule is not offered on this kind of stop |
| What you need to know to decide | Publish | Round number, finding ids, verdict quote and builder reply are all in the stop comment; rounds and cap are in `ticket_state` |
| A recommended option, from an "ask skill" | Build | The handoff grammar has no `recommend` or `know` field. Version 1 does not need it: publishing what exists already answers "what exactly am I being asked" |
| Another round for all 11 | Extend | Eleven calls, one per ticket. Each is checked on its own (`changed`, `already-answered`, `not-applicable`), so the page must show which of the eleven went through |
| Let the driver decide, with a note | Build (small) | *Hand off* is not this: it moves the ticket to `handed-off`, out of the factory. Nothing records who owns a waiting item. Needs an owner on the row and a wake in `driver_inbox` (`enqueue_pull_wake` exists) |
| Driver's list, grouped by cause | Publish | `needs_attention` has the reason, detail and time raised |
| "What the driver is doing" | Change (done) | No plan sentence is recorded anywhere. What is recorded: which session claimed the wake, when, and its result (`driver_inbox`). The canvas now shows that. A flag has no link to a wake yet, so this is Publish plus one join column |
| Take it (driver's item to you) | Build (small) | Same owner field as above |

How the ask should reach the page matters. Putting it in `status.json` strips its links and grows a file that is already 1.2 MB. Better: a read endpoint where the server fetches that one comment from GitHub with your session, as `/api/head` already does. One gap, not verified: a question asked on a Linear issue before any PR exists lives in Linear, and the dashboard server holds no Linear credential.

### Backlog

| Item | Verdict | Evidence and notes |
|---|---|---|
| Counters, gates table, fed today | Works | Feeder waiting items carry `blocked_by` (a ticket or a file) |
| "Then" column, the second wave | Works | Worked out in the browser from the same list. It only sees tickets the feeder has seen; one not yet marked ready is invisible |
| Who can clear it | Works | Follows from where the blocker sits: your inbox, the driver's, in flight, or not in the factory |
| Label it ready | Change (done): GitHub only | The server already writes to GitHub as you, and the feeder only accepts the label from a trusted login, which you are. For Linear the signal is a workflow state moved by a trusted Linear user; the dashboard has no Linear identity for you. See decision 1 |
| Run this next | Change (done): GitHub only | Maps to the `urgent` label, which the claim order already ranks (`ticket_priority`). It reorders tickets that can start; it does not lift a gate. Linear priority is read, never written |

### Tickets

All of it works: search, project filter, the four counts, board and table over the same list, the shipped shelf and the log are re-layouts of `tickets.json`.

### Ticket

| Item | Verdict | Evidence and notes |
|---|---|---|
| Journey, story, live run, checks, what can happen next | Works | `ticket_transitions`, job telemetry, and the chart's own successors (`dashboard_flow.successors`) |
| Verdict and findings quoted in the story | Publish | Same comment read as the Inbox ask |
| Stop this job | Build (small) | Only a queued job can be cancelled (`queue.cancel`). The kill itself exists: `stop_worker` sends SIGTERM then SIGKILL and frees the slot once the worker is confirmed gone, used today for lost and orphaned runs. Missing: a request that asks for it, and a rule for where the ticket goes next |
| Hold the ticket | Change (done) | There is no general hold. `factory:hold` holds a PR at ship only. The canvas now says *Hold at ship*. A hold at any step is a new state in the workflow chart. See decision 2 |

### Report

| Item | Verdict | Evidence and notes |
|---|---|---|
| Five tiles, rounds before ship, handoffs, tokens | Works | Current efficiency and evals pages |
| Shipped per day | Works | `shipped_at` is on every ticket record |
| Model against model | Publish | `lib/harness_report.py` computes this already, per role, harness, model and risk: tickets, jobs, share, rounds to approve, fix rounds, first-push CI, lines, minutes, tokens, cost. A 7-day slice is stored in `routing_live` |
| "Since the mix was saved" | Publish | Every draw records the mix version it used (`shares_version`) |
| Cost where a harness reports none | Publish | `lib/pricing.py` estimates from tokens. Label it an estimate. The 38 jobs with no token count stay unknown |
| Time a ticket waits on you | Publish | `handled_times` and `ticket_transitions`. Older tickets have no transition rows |
| Working time against total time | Publish | Job telemetry against open-to-ship time |
| Wait for a runner, red runs | Publish | `ci_waits`, `ci_events` |
| Share abandoned | Works | |
| Share of slots busy, over time | Build (small) | Only the current value exists. No history of slot use is kept |
| Fixes or reverts within 7 days | Part Publish, part Build | Follow-up tickets on merged PRs are recorded (`followup_filings`). Reverts are not |

### Machine

| Item | Verdict | Evidence and notes |
|---|---|---|
| Needs fixing list, devices, plumbing, log | Works | Health report |
| Slots, Drain, Disable | Works | Existing settings fields. Slot count is refused on mac and box today because `machines.local.yml` sets it there; the page should grey the field and say so (Publish) |
| Take box out of the pool | Works | Same Disable. Refused while the device holds a job |
| Probe box now | Change (done) | The poller already tries every device every 60 seconds. Replaced with when it last tried and what answered |
| Run self-heal now | Change (done) | It runs every 2 minutes on its own and a button cannot override its limits. Replaced with why each stale component has not updated: waiting to stop claiming, in backoff, held stopped, or owned by another account. That state is in `self-heal.state.json` (Publish) |
| Read the runner pool again | Change (done) | Read on every poll. Replaced with the age and the full error (Publish) |
| Restart a component | Extend | No restart request exists today; restarts only happen as a side effect of a settings change or self-heal. New request, same service scripts (`heal.service_argv`). A restart never stops a job, and it respects a stop marker. The pass that applies it only restarts services its own account owns on its own device; anything else waits for that account's or device's own pass, or goes over the per-bot ssh path the device update already uses. A device the host cannot reach cannot be restarted from the page |
| Update code | Extend | `orch heal deploy` and `orch heal devices` exist; this asks for them now instead of on the next pass |
| Hand a fault to the driver | Extend | Self-heal already escalates by webhook; this enqueues the same kind of wake on request |

### Accounts and routing

| Item | Verdict | Evidence and notes |
|---|---|---|
| Sign-in squares, Check sign-in, Pause, max jobs | Works | Check sign-in runs the harness's own status command on the device over ssh |
| Sign in on one device | Works for Claude and Codex | Cursor and Gemini cannot be signed in from the page |
| Sign in everywhere | Extend | The page queues one request per missing device. The broker runs two at a time. Each still needs your code or approval, so it is a guided queue of N steps, not one click. The canvas already draws it that way |
| Add an account to every device | Works | The add request already takes a device list; the page defaults it to all. Claude and Codex only |
| Ratio on build and review | Works | The share table is exactly this, per harness, and is editable from the page today |
| Ratio on orchestrate, plan, QA | Change (done) | Only build and review are drawn by share (`DrawRole`). Every other role takes the first model in its list that has headroom. The canvas now shows an order for those roles |
| A separate mix for `build:perf` | Change (done) | One build table covers every kind of build. What exists instead is a lean per harness: hard tickets, easy tickets, or any. The canvas now shows the lean |
| Choose model and effort per harness | Extend | Lives in `config/routing.yml`, a tracked file. Needs the same database overlay the share table uses |
| Add a second model of the same harness | Change (done) | Shares are keyed by harness, one model each per role. Button is now *Add a harness*. See decision 3 |
| Review share | Works, with a rule to show | A reviewer never comes from the builder's model family. The factory refuses a mix that leaves a builder with no eligible reviewer (`no-cross-family-reviewer`) |
| Name the mix | Extend | Mixes are versioned and audited (`routing_audit`); a name is one column |

The routing mix is sound as an experiment tool. Each ticket's draw is a fixed number from a hash of its repo and number, so assignment is random, repeatable, and cannot be nudged. Because build shares can lean by difficulty, comparisons must be read within a risk band; the report already splits on it. Not verified: whether a ticket already built can change builder for a later fix round when the mix changes.

## 3. What changed on the canvas

1. Inbox: stop options now use the factory's names and consequences. *Overrule the finding*, *Split*, *Change the criterion* (with a field for the new wording), *Fix round*.
2. Inbox, driver tab: "what the driver is doing" shows who picked it up, when, and the result.
3. Ticket: *Hold the ticket* is *Hold at ship*.
4. Machine: three buttons removed, replaced with the reason the fault persists.
5. Routing: shares only on build and review; an order on the other roles; a difficulty lean on build; the cross-family rule stated on review; *Add a harness*.
6. Backlog: *Label it ready* and *Run this next* are GitHub only; the Linear row opens the issue in Linear.

The canvas was checked the same way as before: structure and logic by script, not by eye.

## 4. Wording the build must keep

Every button that changes the factory says how long it takes: "posted, acts on the next poll" for ticket actions, "queued, applies within about 2 minutes" for settings, and shows queued then applied, as the Settings page does today. A refused request shows the factory's own reason.

## 5. Decisions for you

1. **Linear writes.** Marking a Linear ticket ready or urgent from the page means the factory writes to Linear, against the rule that Oliver's Linear Manager is the only Linear bot. Recommended: GitHub tickets get the buttons, Linear tickets get a link that opens the issue.
2. **Hold.** *Hold at ship* costs almost nothing. A hold at any step is a workflow change, with the model check that guards the chart. Recommended: ship the first, ticket the second only if you miss it.
3. **How far routing goes.** Version 1 as now drawn needs no router change. A ratio on plan, or two models of one harness against each other, each need the router extended. Recommended: version 1 first, then plan.
4. **Speed of fixes.** Restart, drain and disable take up to 2 minutes on the settings lane. The sign-in broker's lane takes 2 seconds and could carry them. Recommended: accept 2 minutes in version 1.

## 6. Tickets

See `TICKETS.md`.

## 7. Not verified

- Nothing was run. This is a reading of the code, not a test of it.
- Questions asked in Linear before a PR exists.
- Whether a mix change can move a ticket's later fix rounds to another harness.
- Whether your GitHub session's scope allows adding labels as well as commenting.

## 8. Follow-up checks, at `main` `84e8861`

1. **Labels from the page.** The dashboard signs in through a GitHub OAuth app with scope `repo` (`DASHBOARD_OAUTH_SCOPE`, default `repo`, in `deploy/factory-dashboard-http.py`). That scope covers adding and removing labels, so the label writes need no new permission.
2. **A question with no GitHub comment.** A waiting row carries a comment id only when it is a GitHub comment id (`_comment_id` in `lib/dashboard.py`), and the action endpoint refuses a row with no GitHub target (`no-target`). So the read endpoint serves GitHub comments only. A question that lives on a Linear issue is shown as the row's own detail text with a link out.
3. **A saved mix and tickets in flight.** `_routed` in `lib/dispatch/core.py` restores the builder and reviewer a ticket's latest plan, build or fix step was routed to. A saved mix therefore applies only to tickets routed after it. A reviewer is re-picked only when the stored one has since been refused.
