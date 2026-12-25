# Mission Control: live run view and QA view

Design reference for the rework of the Ticket page (`ticket.html`) into a ticket band with one selected view under it: a live or ended agent run, a QA run, or a QA lane. Approved by Max on 10 December 2026.

- Live canvas (public, needs a browser): https://claude.ai/artifact/ShVtSkNkaqwoEug8yY9keL
- `artboards/` holds each board's HTML source. Styles are inline, so colours, sizes, spacing and copy can be read straight from the file. The `<helmet>` block at the top of each file holds the shared classes.
- `stills/` holds a picture of each board at its design size.

The boards are drawn with a design tool's component runtime (`<x-dc>`, `<dc-import>`, `<sc-if>`, `<sc-for>`, `{{ }}`). None of that ships. Read them for layout, tokens and copy only.

## Fidelity rule

Match each board's layout, hierarchy, copy and states. Use Mission Control's existing tokens, fonts, panel, chip and button classes and the existing PixelStrip; do not paste the boards' inline styles or add raw hex colours where a token exists. Square corners everywhere. Geist for text, JetBrains Mono for labels, ids and numbers. All ticket text, numbers and screenshots on the boards are samples.

A dashed `+ NEW DATA` tag on a board marks a field that needed new backend work. It is not part of the page.

## Boards

| Board | Shows |
|---|---|
| `Main` | Ticket page on a live run: ticket band, run header, the conversation thread, pinned composer, side rail with the Activity card |
| `RunEnded` | Ticket page on an ended run (replay), with "How this run ended" and the pinned footer |
| `TicketBand`, `BandSections` | The ticket band alone, and with each of its three sections open |
| `Parts` | Every other run-view state: nudge states, thread atoms, header and control states, endings, no-thread states |
| `QaRun` | QA run view: verdict, sign-off, Right / Wrong, scenario table, lanes, proof panel |
| `QaLane` | QA lane view with a continuous browser replay (`feed: replay`) |
| `QaCloud` | QA lane view with one checkpoint per finished scenario (`feed: checkpoints`) |
| `QaStates` | Every other QA state, each card naming the field that drives it |
| `Placement` | Where each piece goes: Floor tiles, Inbox QA card, one page with four views, what replaces what |
| `RunPhone`, `RunEndedPhone` | Run views at 390 x 844: only the thread scrolls |
| `QaPhone`, `QaLanePhone`, `QaCloudPhone` | QA views at 390 wide |
| `TopBar`, `StatusLine`, `PixelStrip`, `NewTag` | Existing parts, unchanged |

## The thread is the conversation (14 December)

Max, after using the live thread: it should be what he would see as the user in the agent's own tool, the agent's output to a person, not tool calls and errors. The boards `Main`, `RunEnded`, `Parts`, `RunPhone`, `RunEndedPhone`, `QaLane` and `QaLanePhone` were redrawn for this on 14 December.

- The thread holds the agent's messages (formatted: headings, lists, code, bold, links), what a person sent (a nudge as a block; pause, resume and stop as one-line markers), folded thinking, and one live status line at its end.
- Tool calls, failed-tool output, stream errors, sub-agents and plan chapters are not thread rows. They are in the `Activity` card at the top of the rail: counts per tool kind, sub-agents, the error count with the latest error, and `show activity log`.
- `Parts` draws every thread row kind and the Activity card's three states.

## Addresses

One page, `ticket.html`. The hash selects the view and the band stays:

- `#t=<ticket>&job=<job>`: an agent run, live or ended
- `#t=<ticket>&qa=<run>`: a QA run
- `#t=<ticket>&qa=<run>&lane=<n>`: one lane of a QA run
- `#t=<ticket>` alone: the live run if one is running, else the newest run

## Rules that hold on every view

1. Exceptions, not confirmations. A healthy state gets no badge.
2. One place per fact. The band owns ticket-wide facts; the view owns the run's.
3. The thread scrolls like a chat: it opens at the newest message and follows it; scrolling up stops the follow and shows "N new · jump to live".
4. The band, the run header and the composer never scroll away.
5. Buttons come from the row's `actions` and the flags on `GET /api/session`. The page never offers a control the server would refuse and never makes a request it knows will fail.
6. Labels are the factory's own: `Merge OK`, `Request changes`, `Re-run QA`.
7. Stop always takes the settings route, steerable or not, because it also parks the ticket. A steer stop only ends the process, and the factory then starts a second attempt. Pause is off when the job is not steerable.

## Data

- Agent runs: `status.json` (`running[]`, `telemetry`, `steerable`, `steer_reason`), `tickets.json`, and the job stream `GET /api/jobs/<job>/stream` (kinds: assistant, thinking, tool_start, tool_end, plan, subagent, browser, scenario, steer, error, end). Pair tools by `call_id`.
- QA: `GET /api/qa/runs/<run>` only. Never fetch a lane's `result.json` from the browser. `pass-test-output.txt` is fetched when a scenario's proof opens.
- Tool rows show what the stream carries and no more: a repo-relative path for Read and Edit, a command name or "Running tests" for commands, a pass/fail count on the end event. Never arguments.
- A lane's `feed` is `replay`, `checkpoints` or null. The page branches on that, never on the runner's name.
