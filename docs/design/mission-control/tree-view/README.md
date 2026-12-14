# Mission Control: Tickets page, Tree view

Design reference for a third view on the Tickets page (`tickets.html`), beside Board and Table: a sideways timeline of ticket chains. It shows what is in progress now, what waits behind it, and the done work that led here, folded away until asked for. Approved by Max on 14 December 2026 ("I like the tree view a lot"; "file the tickets").

- Live canvas (public, needs a browser): https://claude.ai/artifact/RqJjxrQqdmdVcu8CpStFxQ
- `artboards/` holds each board's HTML source. Styles are inline and in the `<helmet>` block, so colours, sizes, spacing and copy can be read straight from the file. `Tree.dc.html` is the component every board mounts; its `renderVals()` is a working layout and the reference for the layout rules below.
- `stills/` holds a picture of each board at its design size.

The boards are drawn with a design tool's component runtime (`<x-dc>`, `<dc-import>`, `<sc-if>`, `<sc-for>`, `{{ }}`). None of that ships. Read them for layout, tokens, copy and the layout algorithm only.

## Fidelity rule

Match the boards' layout, hierarchy, sizes, copy and states. Use Mission Control's existing tokens (`--bg`, `--panel`, `--panel-hi`, `--dim`, `--line-hi`, `--text`, `--text-2`, `--muted`, `--ok`, `--warn`, `--codex` for the blue), fonts, `.panel`, `.mc-tk-view` buttons and the existing PixelStrip (`PX.strip`). Add a raw colour only where the tables below give one that has no token. Square corners everywhere. Geist for text, JetBrains Mono for labels, ticket ids and numbers. Every ticket, count and date on the boards is a sample. A dashed `+ NEW DATA` tag on a board marks data that did not exist yet; it is not part of the page. The page header on boards 1 and 3 (heading, sentence, five counters) only shows where the view sits; it is not specified here and must not be built.

## Boards

| Board | Shows |
|---|---|
| `Main` | The Tickets page in Tree view at 1440 wide: now and what is ahead, the past folded into piles |
| `Back` | After "One more day back": today becomes a day column, older work stays in the pile |
| `Phone` | The same view at 390 wide |
| `Empty` | Nothing to show |
| `Ahead` | One chain minutes after 30 tickets were filed: 7 in progress, the rest lined up to 9th in line |
| `History` | All the way back: four day columns, chains starting and ending on different days |
| `Anatomy` | The tile, its looks, the four lines and the frame, with every size, colour and type value |
| `Rules` | Chains, columns, rows, lines, controls, what is left out, the data it needs |
| `Tree` | The component itself |
| `TopBar`, `PixelStrip`, `NewTag` | Existing parts, unchanged |

Where a board and this file differ, this file wins: it was written after reading the code.

## Decisions

1. Tree is a view, not a page. Board and Table do not change. The Backlog page does not change.
2. A tile is only the ticket: a strip, a type chip, the ticket id, its name. No status word, stage, bot, model, round, timer or heartbeat.
3. A tile is a link to that ticket's page. No selection state, no side panel, no actions in the tree.
4. Slices are never drawn. A ticket the planner cut into slices is one tile.
5. The view is mostly now and what is ahead. Done work is one pile per chain until the viewer goes back, a day at a time or all the way.
6. No type filter and no search in the tree. The page's project filter applies: it keeps the chains whose `id` is in that project. Its search box and open / shipped / stopped filter do not change the tree.

## Words

Use these on the page, never the internal ones: done (shipped), in progress, needs you, waiting, not started, leftover (a review follow-up ticket), chain (tickets joined by links), pile (done tickets folded away).

## Data: `status.json` → `tree`

The snapshot publishes one block. `tree` is `null` when the feeder has never polled.

```
tree: {
  days: 0..14,            # day columns available: 1 + the largest done_days_ago listed, 0 when no done ticket is listed
  chains: [{
    id: "<repo>#<issue>", # the chain's lowest-numbered root ticket; stable while the chain lives
    name: str,            # the root ticket's title, cleaned as tiles are
    more: int,            # other root tickets in the chain ("and N more"), 0 when one root
    type: str | null,     # the root ticket's type word
    older_done: int,      # done tickets shipped 14 or more days ago, counted here and not listed
    tickets: [{
      key: "<repo>#<issue>",
      address: "<repo>#<ticket_id>",   # what ticket.html#t= takes
      label: "factory#4464",           # short repo and issue, or the Linear id
      title: str,                      # at most 120 characters, title prefix removed
      type: "feature" | "bug fix" | "refactor" | "perf" | "docs" | null,
      state: "done" | "progress" | "needs-you" | "waiting" | "not-started",
      leftover: bool,
      depends_on: ["<repo>#<issue>", ...],  # keys of tickets in this chain only
      done_days_ago: int | null             # 0 = shipped today, New York time; null unless done
    }]
  }]
}
```

Every string goes through the snapshot's usual cleaning and redaction.

### Where each field comes from

| Field | Source |
|---|---|
| links | `feeder_items.depends_on` (every `Depends on` / `Blocked by` ref and Linear blocks relation) and `feeder_items.split_parent` (`Split from #N`), written by the feeder each poll that sees the ticket |
| leftovers | `followup_filings`: a row with an `issue_number` and status `filed` or `commented` is a leftover of the ticket in its `ticket_id`. Status `auto_closed` gets no tile |
| type | `feeder_items.ticket_type` (`feature`, `bug-fix` → bug fix, `refactoring` → refactor, `perf-issue` → perf); failing that the title prefix (`feat`, `fix`, `refactor`, `perf`, `docs`); neither → null. A leftover's type is not shown: its chip reads `leftover` |
| title | the feeder item's title with a leading `type(scope):` prefix removed. A leftover's is "Fixes left by the review of #N", N being its source ticket's issue |
| state | see below |
| `done_days_ago` | the ticket row's `shipped_at`, as whole calendar days before the snapshot's day in `America/New_York` |
| `address` | the tracked ticket row's `repo#ticket_id` when the ticket is tracked, else `repo#issue`, the rule the Backlog page's gate link uses |

### State

| State | When |
|---|---|
| `done` | the tracked ticket row has `shipped_how` |
| `needs-you` | the tracked ticket row has a `wait` (a person is asked), or the feeder item is `refused-intake` |
| `progress` | any other tracked ticket, or a feeder item that is `feeding`, `error`, `fed` or `done` |
| `waiting` | a feeder item that is `eligible`, `waiting-capacity` or `waiting-blocked` |
| `not-started` | a leftover with no feeder item and no tracked ticket |

A ticket that was abandoned or closed without shipping gets no tile. A ticket cut into slices takes its slices' state: `done` when it has shipped, else `needs-you` if any slice is, else `progress` if any slice is, else `waiting`. Its slices' links to tickets outside it become its own links.

### Chains

- A chain is every ticket joined by links, leftovers included. A ticket with no link is a chain of one.
- Root tickets are those that depend on nothing in the chain. The chain is named by its lowest-numbered root; `more` counts the other roots.
- Published: every chain with a ticket that is not done, with its done tickets from the last 14 days (`done_days_ago` 0 to 13). A finished chain is published only if its last ticket shipped today, or no longer ago than the oldest done ticket listed for an unfinished chain.
- Order: chains with a ticket in `progress`, `waiting` or `needs-you` first; then chains where only `not-started` tickets remain; then finished chains. Inside a group, lowest root ticket first.

## Layout

One pure function turns `tree` and the view state into positions: `treeLayout(tree, {back, compact, now})`. `back` is 0 (folded), 1 to `days`, or `"all"`; `compact` is the layout under 700 wide; `now` is the snapshot's `generated_at_epoch`, from which day headings are worked out. Its first half, `treeColumns`, works out the columns and each chain's facts; `treeLayout` adds rows, bands and lines. It returns plain data, every length in px from the top left of the timeline:

```
{
  back, width, height, scrollTo,
  columns:  [{key, kind, x, w, label, sub}],   # kind: earlier | last-done | day | now | ahead; a day's w spans its sub-columns
  now:      {x, w},                             # the tint
  dividers: [x, ...],
  bands:    [{chain, y, h, finished, name, more, type, summary,
              bar: {done, progress, needsYou, waiting, notStarted}, label: {w, h}}],
  tiles:    [{key, chain, x, y, w, h, state, type, leftover, label, title, address}],
  piles:    [{chain, x, y, w, h, count, words, hint}],
  lines:    [{kind, x, y, w, h, up}],           # kind: done | flow | wait | leftover; one rectangle per straight run
  arrows:   [{kind, x, y}],                     # kind: flow | wait
  caps:     [{x, y}]
}
```

`columns[].key` is `earlier`, `last-done`, `day-<done_days_ago>`, `now` or `ahead-<depth>`.

### Columns, shared by every chain, left to right

| Column | Holds | Present |
|---|---|---|
| Earlier | one pile per chain | when any chain has done tickets older than the first day shown (or `older_done`) |
| Last done | done tickets that a ticket not done depends on directly | only when `back` is 0, and only if there are any |
| Day columns | done tickets, in the day they shipped, oldest day first | only when `back` > 0: the last `back` days, today included (`"all"` is `days`) |
| Now | tickets in `progress` and `needs-you` | always |
| Next in line, 2nd in line, … | tickets `waiting` or `not-started`, by depth | always at least Next in line |

- Depth: 1 when every ticket it depends on is done, in progress or needs you; otherwise 1 more than its deepest dependency. As many columns as the deepest ticket needs.
- Inside a day, a ticket that depends on another shown ticket from the same day sits one sub-column to its right. A day is as many columns wide as its longest same-day run.
- When `back` is 0, a done ticket that nothing unfinished depends on directly is in the pile.
- A finished chain shows only while the day it finished is on screen. Today always is.

Headings: `Earlier` "folded away"; `Last done` "what came right before"; a day `Sat 12 Dec` or `Sun 13 Dec · today` with "N done"; `Now` "in progress"; `Next in line` "waiting on one thing"; `2nd in line` "waiting on two in a row"; `3rd in line`, `4th in line`, … with no sub-line.

### Rows

Each chain is a band. Inside a band every column stacks its tiles on whole rows.

- A tile takes the row nearest the average row of the unfinished tickets it depends on that sit to its left; with none, of the done ones. Ties go to the lower ticket number, and never two tiles in one column and row.
- When a leftover and a ticket want the same row, the ticket gets it.
- A ticket in progress with nothing to its left keeps its place from the top, in ticket order.
- Any other tile with nothing to its left moves to the average row of the tiles that depend on it.
- The pile takes the average row of the tiles joined to it.

### Lines

One line per link whose two ends are both on screen, from the earlier ticket to the later one. A link to a ticket in the pile starts at the pile. A link to a ticket outside the chain draws nothing. A line leaves the right edge of the earlier tile at half its height, runs level to the middle of the gap before the later tile, turns up or down, then runs level into the later tile at half its height. Lines sit under tiles.

| Line | Joins | Stroke | Motion and end |
|---|---|---|---|
| done path | a done ticket (or a pile) to a ticket that depends on it | 2px solid `#4f7a4a` | still, no arrowhead |
| waiting on work in progress | a ticket in progress or needing you, to a ticket waiting on it | 2px dashes 4 on 4 off, blue `#7aa2f7` | dashes travel toward the waiting tile, 8px every 0.8s in 8 steps; arrowhead 8 long, 10 high |
| waiting on a waiting ticket | a waiting or not-started ticket, to a ticket waiting on it | 2px dashes 4 on 4 off, `#8b93b8` | still; arrowhead 8 long, 10 high |
| leftover | a ticket to its leftover | 2px dots 2 on 4 off, `#8b93b8` | still, no arrowhead |

A finished chain shown all the way back ends with 16px more of the done path and a 10 by 10 square of `--ok`.

## Sizes (px)

| Item | At 700 wide and up | Under 700 wide |
|---|---|---|
| Tile | 236 by 88 | 208 by 88 |
| Column | gap 40, a column every 276 | gap 28, a column every 236 |
| Row | a row every 100 | same |
| First column starts | at 246 (a 226 label column, then 20) | at 12 |
| After the last column | 24 | 24 |
| Heading row | 50 high, heading at top 8 | same |
| Chain band | padding 14 above and below its tiles, at least 132 high, 10 between bands, 12 after the last | no minimum; a 62-high label strip above the tiles |
| Chain label | 226 wide, full band height, sticks to the left edge while the timeline scrolls | 342 by 62, sticks to the left edge |
| Now column tint | from 20 left of the column, 276 wide, full height: `rgba(122,162,247,.10)`, 1px edges `rgba(122,162,247,.45)` | 236 wide |
| Day divider | 1px `--line-hi`, 20 left of each day's first column | 14 left |

Chain label: name in Geist 14/18 weight 600, two lines ("and N more" in weight 400, `--text-2`); type tag in JetBrains Mono 12 with a `--line-hi` border; an 8px progress bar on `--dim` with one share per ticket (done `--ok`, in progress blue, needs you `--warn`, waiting `--text-2`, not started `#3b4261`); the count line in Geist 12/16 `--text-2`. Under 700 wide: the name on one line, then a 72-wide bar and the count on one line, no type tag.

## Tile

236 by 88 block, the whole block one link. A 12px PixelStrip on top (cells of 4). Text starts 12 from the top with padding 8 10 0. Row 1: the type chip (JetBrains Mono 11, weight 500, padding 0 6, 1px border `rgba(169,177,214,.4)`, fill `rgba(169,177,214,.09)`, `--text-2`; left out when the type is null), then the ticket label in JetBrains Mono 13/18 bold, one line with an ellipsis. Row 2, 4 below: the name in Geist 13/17, two lines at most. Inner ring `inset 0 0 0 1px rgba(255,255,255,.07)`. Hover: brightness 1.2.

| Look | Strip | Block | Name |
|---|---|---|---|
| done | `decay`, still, `--ok` | `--panel-hi` | `--text-2` |
| in progress | `field`, moving, blue `#7aa2f7` | `#2e3558` | `--text` |
| needs you | `static`, still, `--warn` | `--panel-hi` | `--text` |
| waiting | `static`, still, `#6b7399` | `--panel-hi` | `--text` |
| not started | none | `--bg` with outline `1px dashed #6b7399`, offset -1 | `--text` |
| pile | `decay`, still, `--ok` | `--panel-hi` with a second edge `4px 4px 0 -1px var(--bg), 4px 4px 0 0 #35503a` | count in JetBrains Mono 22/26 bold `--ok`, words in Geist 14 `--text-2`, hint in JetBrains Mono 12 `--accent` |

The strip is the only thing that says where a ticket stands. The in-progress strip is the only one that moves, and it is still under `prefers-reduced-motion`, as are the blue dashes.

## Copy

- Dates: the dashboard's New York day format (`ETDAY` in `story_core.js`, "Sat, Dec 12"). The boards' "Sat 12 Dec" is a sample of where a date goes.
- Controls: `◂ One more day back`, `◂◂ All the way back`, `Fold the past ▸`.
- Sentence beside them: "Now and what is ahead. The past is folded into a pile at the start of each chain." · "Back to Sat 12 Dec. Scroll sideways." · "All the way back to Thu 10 Dec, where the oldest chain began. Scroll sideways."
- Legend line under it: "A tile is a ticket. The strip on top is green when it is done, moving while it is in progress and grey while it waits." then one sample of each line: "the path already done", "waiting for work in progress", "waiting for something that is also waiting", "fixes a review left behind".
- Pile: "27 tickets done" / "1 ticket done" / "3 leftovers done", hint "Show one more day back" (no hint once every day is shown).
- Label column heading: `CHAINS OF TICKETS`.
- Count line: tickets, not leftovers: "23 of 30 done · 1 in progress · 2 waiting"; "All 4 done"; "1 ticket done"; "1 ticket in progress"; "2 tickets · 1 in progress · 1 waiting"; then "1 needs you", "1 leftover in progress", "1 leftover not started" / "3 leftovers not started"; a finished chain adds "finished Sat 12 Dec".
- Empty: sentence "Nothing in this project is in progress, waiting or finished in the last day."; box heading "No chains to show"; line "When a ticket in this project is labelled ready, its chain appears here. Finished chains leave this view the day after they finish; the Table view keeps them."

## Controls and scroll

- "One more day back" shows one more day column; a pile does the same. Both controls that go back are hidden once every day is shown. "Fold the past" returns to `back` 0 and shows only after going back.
- The timeline scrolls sideways inside its box; the page scrolls up and down. Chain labels stick to the left edge. A day's heading stays in view while any of its columns is.
- On opening and after each control: scrolled so four columns sit between the chain labels and Now when folded, two after going back; under 700 wide Now starts 76 from the left edge. (The `History` board is drawn unscrolled so the whole timeline shows.)
- Keyboard: Tab reaches the controls, then each band's tiles and pile left to right. Focus shows the dashboard's usual ring.
- A poll redraws in place: it keeps `back` and the sideways scroll position.

## Where the code goes

New files, so parallel tickets do not collide:

- `lib/ticket_chains.py`: the pure chain model (tickets, links, states, chains).
- `lib/dashboard_tree.py`: reads the rows and publishes `tree`; one call from `lib/dashboard.py`.
- `lib/dashboard_static/js/tickets_tree_layout.js`: `treeLayout`, pure, tested under node the way `live_thread.js` is.
- `lib/dashboard_static/js/tickets_tree.js` and `lib/dashboard_static/css/tickets_tree.css`: drawing and controls, joined into the Tickets page's script and stylesheet by `lib/dashboard_pages/tickets.py`.

The tree is drawn in the browser from the polled snapshot, because the layout depends on how far back the viewer has gone. The server sends the empty pane.

## Hooks

Markup the tests and QA lanes rely on:

| What | Hook |
|---|---|
| view button | `button[data-tk-view="tree"]`, label `tree`, in `#mc-tk-views` |
| pane | `div#mc-tt[data-pane="tree"]` inside `#mc-tk-body`; shown when `#mc-tk-body[data-view="tree"]` |
| sentence | `.mc-tt-say` |
| controls | `button[data-tt-back="more"]`, `button[data-tt-back="all"]`, `button[data-tt-back="fold"]` |
| timeline box | `.mc-tt-scroll` |
| column heading | `.mc-tt-head[data-col="<column key>"]` |
| Now tint | `.mc-tt-now` |
| chain band | `.mc-tt-band[data-chain="<chain id>"]`; its label `.mc-tt-label`, name `.mc-tt-name`, count line `.mc-tt-count` |
| tile | `a.mc-tt-tile[data-ticket="<ticket key>"][data-state="<state>"]`; chip `.mc-tt-chip`, label `.mc-tt-id`, name `.mc-tt-title` |
| pile | `button.mc-tt-pile[data-chain="<chain id>"]` |
| line | `i.mc-tt-line[data-kind="done|flow|wait|leftover"]`; arrowhead `i.mc-tt-arrow`; end square `i.mc-tt-cap` |
| empty state | `.mc-tt-empty` |

## QA sites

`deploy/qa-dashboard-lane.py` mounts two seeded sites from fixture packs: `/tickets-tree/` (chains in every state) and `/tickets-tree-empty/` (`tree.chains` empty). The `/tickets-tree/` pack holds, in `maxharris1/factory`, every ticket's `address` being its own key:

| Chain (named by its root) | Tickets |
|---|---|
| "Publish the tree block" (feature) | #201 "Publish the tree block", done 2 days ago · #202 "Lay out the columns", done 1 day ago, depends on #201 · #203 "Lay out the rows", done today, depends on #202 · #204 "Draw the tiles", in progress, depends on #203 · #205 "Draw the lines", waiting, depends on #204 · #206 "Add the controls", waiting, depends on #205 · #207, the leftover of #204, not started |
| "Read the clock once per poll" (bug fix) | #211 "Read the clock once per poll", needs you · #212 "Show the poll time on Machine", waiting, depends on #211 |
| "Record the poll time" (no type) | #231 "Record the poll time", in progress |
| "Rename the report columns" (refactor) | #221 "Rename the report columns", done today · #222 "Drop the unused report totals", done today, depends on #221 |

`days` is 3. Folded, the columns are Earlier, Last done, Now, Next in line, 2nd in line. The bands come in the order above. The count lines read "3 of 6 done · 1 in progress · 2 waiting · 1 leftover not started", "2 tickets · 1 needs you · 1 waiting", "1 ticket in progress" and "All 2 done · finished <today>".

## Not in this build

- Reading open issues that are not labelled ready, other than leftovers the factory filed itself.
- A backfill of links for tickets that shipped before the feeder started recording them. Such tickets appear as chains of one, or not at all once shipped.
- Any change to the Backlog page, the Board or Table views, or the ticket page.
- A tree name written at filing. Chains are named by their root ticket.
