# Mission Control rethink: specification

Read `README.md` first. Section numbers here are cited by the tickets.

## 1. What the dashboard is for

Max named three jobs, in this order (2026-11-29):

1. Clear what is waiting on him.
2. See at a glance whether the factory is moving.
3. Follow one ticket's story.

Tuning the machine is tucked away, but when something is broken he must be able to fix it from the page, including from a phone.

## 2. Principles

1. **One question per screen.** Floor: what is on the floor now. Inbox: what is waiting, and on whom. Backlog: what has not started, and why. Tickets: where is every ticket. Ticket: what happened to this one. Report: is it getting better. Machine: what is broken and how do I fix it.
2. **Everything that waits is in the Inbox.** The Floor shows only work in motion and the capacity around it.
3. **An ask is shown word for word**, with every option and what each option does. Nobody should have to open GitHub to learn what they are being asked.
4. **A fault comes with its fix or its reason.** If the page cannot fix it, it says why and who can.
5. **Nothing is shown that the factory does not know.** Unknown is written as unknown.

## 3. Screens and addresses

New screens are served beside the live ones until cutover (`STATUS.md` decision 6).

| Screen | Address until cutover | Artboard | Stills | Replaces at cutover |
|---|---|---|---|---|
| Floor (home) | `floor.html` | `Floor`, `FloorPhone` | `floor`, `phone-floor` | `index.html` (Lanes) |
| Inbox | `inbox.html` | `Main`, `InboxPhone` | `inbox-yours`, `inbox-yours-question`, `inbox-yours-criterion`, `inbox-driver`, `phone-inbox` | the attention strip and the Lanes inbox panel |
| Backlog | `backlog.html` | `Backlog` | `backlog`, `backlog-filtered` | the Lanes intake panel |
| Tickets | `tickets.html` | `Tickets` | `tickets-board`, `tickets-table` | `job.html` and `activity.html` |
| Ticket | `story.html?ticket=…` | `Ticket`, `TicketPhone` | `ticket`, `phone-ticket` | `ticket.html` |
| Report | `report.html` | `Report` | `report` | `efficiency.html` and `evals.html` |
| Machine: health and devices | `machine.html` | `Machine` | `machine` | `health.html` |
| Machine: accounts, routing, rules | `accounts.html` | `Settings` | `machine-accounts-routing`, `machine-routing-review`, `machine-routing-plan` | `settings.html` |

Parts: `TopBar` (`part-top-bar`), `StatusLine` (`part-status-line`), `SlotTile` (`part-slot-tile`), `PixelStrip` (`part-pixel-strip`), `NewTag` (`part-new-tag`, a design note, never built).

The Backlog is reached from Tickets and from the Floor's line bar. It is not in the navigation.

## 4. Shell (ticket P1)

- **Navigation:** Floor · Inbox [count waiting on Max] · Tickets · Report · Machine. The brand links to Floor.
- **Header band:** the dither band from the live shell, load tied to running slots over total slots.
- **Pulse line**, on every screen except Floor: working · waiting · shipped in the last window · the slowest point · waits on you · driver · machine. On Floor the line bar carries the same facts, so the pulse line is off.
- **Status line:** as live.
- **Phone:** compact top bar, pulse line reduced to working, waiting, you, machine; a bottom tab bar with Floor, Inbox, Tickets, Machine.

| Value | Real source |
|---|---|
| working | running jobs in the snapshot |
| waiting | open tickets not running |
| shipped in N | ticket records with `shipped_at` inside the window the Lanes page uses today |
| slowest point | the stage with the longest median wait among tickets in it now; CI uses the CI lane's wait |
| waits on you | rows whose `wait` names Max, as the live cockpit counts them |
| driver | open attention flags (ticket D1). Omitted until that data is in the snapshot |
| machine | components down in the health report |

## 5. Screens, region by region

### 5.1 Floor (P2; Pause intake in A8)

| Region | Real source |
|---|---|
| Line bar: Backlog, Queue, Plan, Build, CI, Review, Ship, Shipped | Counts by the same phase grouping the live Tickets board uses. Backlog is feeder items waiting behind a gate. Each cell links to Tickets filtered to that phase; Backlog links to `backlog.html`. Each cell's strip effect follows the live state-to-effect table |
| Waits on | As the pulse line |
| Working now | One row per device. **Desktop: every slot is a tile, idle slots included, as the live Lanes page draws them** (dashed tile, `twinkle` strip, the word idle). **At 600 px and below: running jobs are tiles and idle slots are a thin rail of squares with a count.** A device that cannot be reached shows its probe state and a link to Machine |
| CI lane | The live CI lane, moved here unchanged |
| Stalled PR chips | PRs waiting for a runner, oldest first, with the attention note if one exists |
| Headroom | `usage` per bot account, as the live Efficiency page |
| Tape | The live "Just happened" list |

### 5.2 Inbox (P3, P4; new actions in A1, A2, A5)

Four owner cells: Yours, The driver's, On another ticket (links to Backlog), The machine (links to Machine).

**Yours.** A list grouped by kind, and one decision card.

| Card region | Real source |
|---|---|
| Title, PR, waited | The waiting row |
| The ask | The comment the row's `wait.comment_id` names, fetched through the read endpoint (ticket S1). Shown word for word. If there is no GitHub comment, show the row's `wait.detail` and a link to the ticket |
| Options | The actions the row lists, each with its consequence from section 6. An option is a real button |
| Words field | Shown when the chosen action takes words: an answer, or a new criterion |
| What you need to know | From the same comment: round and cap, finding ids, the quoted verdict, the builder's reply. Plus "holds up N" from the feeder's gate data |
| Read it in full | Links to the verdict and the builder's last reply on GitHub |

**The driver's.** Open attention flags grouped by cause, most flags first. Each group: what happened (the flag's detail), why it matters (section 6.3), who has it (which driver session claimed the wake, when, and its last result, or "not picked up yet").

### 5.3 Backlog (P5; label writes in A3)

| Region | Real source |
|---|---|
| Counters | Feeder: labelled ready, fed, waiting behind a gate, can start now; idle slots |
| Gates | One row per blocker, most tickets released first. Built in the browser from each waiting item's `blocked_by` |
| Who can clear it | Section 7 |
| Starts when it clears | The waiting tickets that name this blocker |
| Then | The tickets that wait on those tickets. Only tickets the feeder has seen can appear |
| Can start now | Waiting-on-capacity items in the feeder's order |
| Fed today | Feeder items fed since local midnight |

### 5.4 Tickets (P6)

Search, project filter, a state filter (backlog · open · shipped · stopped), the open tickets as a board or a table with a toggle that remembers the choice, the shipped shelf, and the log. All from `tickets.json` and the handoff and verdict lists the live Tickets and Activity pages use. Identical threads fold into one line with a count.

### 5.5 Ticket (P7; Hold at ship in A3, Stop this job in A9)

| Region | Real source |
|---|---|
| Hero | The live ticket page's facts, plus three sentences: where it is, how it got here, what comes next |
| Journey | The live journey canvas, unchanged |
| The story | One row per visit from `ticket_transitions`: state, who, what happened, duration. A review row opens to show the verdict and each blocking finding, fetched through the read endpoint. The current row shows the job's exposure facts |
| Live run, Checks | As live |
| What can happen next | The chart's successors of the current state |

### 5.6 Report (P8)

| Region | Real source |
|---|---|
| Five tiles, rounds before ship, who hands work to whom, where the tokens went | The live Efficiency and Evals pages |
| Cost where a harness reports none | Estimated from tokens (`lib/pricing.py`) and labelled estimated (D3) |
| Shipped per day | 14 bars counted from `shipped_at` |
| Model against model | The harness report, split by role, harness, model and risk, for the current mix version (D3) |
| Time a ticket waits on you, working time against total, wait for a runner | D4 |
| Share of slots busy, fixes or reverts within 7 days | Not measured yet. Show the tile with "not measured yet" |

### 5.7 Machine: health and devices (P9; restart and update in A4; hand to driver in A5)

| Region | Real source |
|---|---|
| Needs fixing | Health report, worst first: devices out of reach, components down, components on old code, CI pool unreadable. Each with its reason (D2): the last probe answer, the self-heal decision per component, the CI pool error |
| How a fix gets there | Fixed text, with the lane latencies |
| Devices | One card per device: components, slots held, and the levers that exist today: slots, Drain, Disable. A lever set in `machines.local.yml` is greyed with that reason (D2) |
| Plumbing, poller.log | As the live System page |

### 5.8 Machine: accounts, routing, rules (P10, P11; A6, A7)

| Region | Real source |
|---|---|
| Accounts | One row per account: headroom, plan, a square per device for sign-in state, Sign in, Check sign-in, Pause, max jobs. All existing operations |
| Sign in everywhere | A6 |
| Add an account | The existing add operation, with every device that runs the harness pre-selected |
| Routing | Section 8 |
| Rules and limits | Read-only, from the snapshot's `projects` and the fixed limits in code |

## 6. Inbox reference

### 6.1 Kinds of wait

| Group heading | Row's `wait.why` |
|---|---|
| Review stopped on a repeat | `repeat-stop` |
| A question for you | `question` |
| A criterion in dispute | `unsat` |
| Stopped, needs a call | `stuck`, `capped`, `blocked` |
| Waiting for your OK | `awaiting-ok`, `visual-qa-review` |
| A plan to approve | plan and plan-size waits |

### 6.2 Options and what each one does

Buttons that exist today come from `lib/max_actions.py`. The stop options come from `STOP_OPTIONS` in `lib/dispatch/verdict/repeat.py`; use its wording for the consequence. They become buttons in ticket A1.

| Option | Shown on | What it does | Ticket |
|---|---|---|---|
| Another round | repeat, capped | The builder resumes the fix; the reviewer checks again. At the cap it also adds one round | P3 |
| Fix round | unsat | The criterion stands; the builder gets a fix round. The round counts | P3 (today's another-round) |
| Overrule the finding | repeat, capped | Records the decision and queues one review of the current head. No fix, no round spent. Later reviewers are told | A1 |
| Split | repeat, capped, unsat | Closes this PR so smaller tickets can be filed | A1 |
| Change the criterion | unsat | The new wording replaces it; the review resumes at the same round | A1 |
| Answer | question | Posts the answer; the builder continues | P3 |
| Requeue | stuck | Queues the failed step again | P3 |
| Resume | blocked | Resumes a blocked review | P3 |
| OK, Request changes, Rerun QA | awaiting-ok, visual-qa-review | As live | P3 |
| Approve plan | plan waits | As live | P3 |
| Hand off | any | The ticket leaves the factory with its PR open | P3 |
| Close | any | Ends the ticket and closes the PR | P3 |
| Let the driver decide | any | Passes the item to the driver with a note | A5 |

### 6.3 Driver causes: why it matters

| Attention reason | Why it matters |
|---|---|
| `critical-path-blocker` | Tickets behind it can never start until it is fed or closed |
| CI never started on a pushed head | The PR sits in Build with checks pending |
| A review past its round cap | The ticket cannot move until a round is granted or it ends |
| A question unanswered | The builder is parked on it |
| `intake-refused` | The ticket will not be fed until its body is fixed |
| any other reason | Show the reason code and the detail; no invented sentence |

## 7. Backlog: who can clear a gate

| Where the blocker is | Shown as | Action |
|---|---|---|
| Waiting on Max | you | A link to the Inbox |
| An attention flag the driver owns | the driver | none |
| A job is running on it | a bot working on it, strip in the bot's colour | none |
| Open in a tracked GitHub repo, not labelled ready | nobody yet | Label it ready (A3) |
| Open in Linear, not in the intake state | nobody yet | A link that opens the issue in Linear. **The dashboard never writes to Linear** |
| Held by a file another ticket is changing | the ticket holding the path | none |
| Cannot be resolved | unknown | none |

## 8. Routing

What the router does today (`lib/role_router.py`), which the editor must mirror:

- Only **build** and **review** are drawn by ratio. Shares are per harness and add up to 100.
- A build share carries a lean: hard tickets, easy tickets, or any.
- A share of 0 keeps the harness as a fallback.
- A reviewer never comes from the builder's model family. A mix that leaves a builder with no eligible reviewer is refused.
- Each ticket's draw is a fixed number from a hash of its repo and number. A ticket keeps the builder and reviewer its latest step was routed to, so a saved mix applies only to tickets routed after it.
- **Plan, orchestrate and QA** take the first harness in their list that has headroom. No ratio. The editor shows the order.
- One model and one effort per harness per role.

P11 builds what can be saved today: build and review shares and the lean. A7 adds model, effort, order and a name for the mix. A ratio on plan, and two models of one harness, are not in this design (`STATUS.md`).

Refusal reasons to show in words: `build-total`, `review-total`, `no-cross-family-reviewer`, `empty-pool`.

## 9. Sample values on the artboards

Treat every literal on an artboard as a sample: counts, ticket ids, titles, PR numbers, model names, account names, times, dollar amounts, log lines, the ask on `cleffy#285`. They were read from the live dashboard on 2026-11-29 at about 11:40 PM ET so the mock-ups would look true. None of them may appear in the build.

Text in square brackets is a value the mock-up did not capture. Section 5 names its real source.

## 10. Lane wording

| Lane | Wording on the control | Then |
|---|---|---|
| Ticket action | "Posted. The factory acts on its next poll, usually within 4 minutes." | The row leaves the list when the snapshot shows it moved |
| Settings request, restart, routing save | "Queued. Applies within about 2 minutes." | queued, then applied or refused with the reason |
| Sign-in | "Starting…" | The broker's own states |
