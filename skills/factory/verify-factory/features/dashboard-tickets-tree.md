# Dashboard Tickets Tree

An operator switches the Tickets page to its Tree view on the default boot's `/tickets-tree/` site and reads the chains of tickets laid out sideways: what is in progress now, what waits behind it, and the done work folded into a pile at the start of each chain. They go back a day, all the way back and fold the past again, check the same view on a phone, see the empty state on `/tickets-tree-empty/`, and confirm the default site publishes a `tree` block that the view draws without a script error. `docs/design/mission-control/tree-view/README.md` is the contract: its "Hooks" give the selectors and its "QA sites" give the seeded chains.

## Sub-features

- `tickets-tree-switch` adds the `tree` button to `#mc-tk-views` and keeps the chosen view across a reload.
- `tickets-tree-frame` draws the column headings, the Now tint, the chain bands in their order, each band's label, type tag, progress bar and count line, and the `CHAINS OF TICKETS` heading.
- `tickets-tree-tiles` draws one link per ticket with its PixelStrip look, type or `leftover` chip, label and title.
- `tickets-tree-piles` folds each chain's older done tickets into a pile button that goes one day back.
- `tickets-tree-lines` joins tickets with the done path, the moving blue waiting line, the still waiting line and the dotted leftover line, explained by the legend.
- `tickets-tree-back` goes one day back, all the way back and folds the past again, keeps Now in sight, and keeps the state and sideways scroll across polls.
- `tickets-tree-compact` lays the view out under 700 wide.
- `tickets-tree-empty` shows `No chains to show` when there are no chains.

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/tickets-tree/tickets.html` (the lane prints it as `tickets tree:`), or `/tickets-tree-empty/tickets.html` (`tickets tree empty:`), or `/tickets.html` on the default site.
- Click `tree` beside `board` and `table` above the ticket list.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running with the default seed (no `QA_LANE_PACK` set); it mounts `/tickets-tree/` and `/tickets-tree-empty/` from `tests/fixtures/dashboard_tree/`.
- `Doctor` in `../SKILL.md` passes.
- Use one browser context for the whole journey at a 1440x900 viewport unless a step says otherwise, and start collecting browser events before the first navigation (see `Proof`).

The lane rewrites the `/tickets-tree/` snapshot each time its `tickets.html` loads, so `generated_at` is the load time and the day headings name the New York days around it. Below, `<today>`, `<yesterday>` and `<2 days ago>` stand for those days in the dashboard's day format (`Tue, Dec 15`), and `<TODAY>` and the like for the same day upper-cased, as headings show it. Every ticket key is `maxharris1/factory#<n>` and every tile links to `ticket.html#t=maxharris1%2Ffactory%23<n>`.

- **View switch.** Open `/tickets-tree/tickets.html`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. `#mc-tk-views` holds three buttons reading `board`, `table` and `tree`. Click `tree` (`button[data-tk-view="tree"]`): it has `aria-pressed="true"`, `#mc-tk-body` has `data-view="tree"` and `div#mc-tt[data-pane="tree"]` is visible while the board and table panes are hidden. Reload and wait as before: `tree` is still pressed and the tree is drawn without a click, because the page keeps the view in `localStorage` key `mc-tickets-view`.
- **Folded frame.** `.mc-tt-say` reads `Now and what is ahead. The past is folded into a pile at the start of each chain.` Two controls show, `◂ One more day back` (`button[data-tt-back="more"]`) and `◂◂ All the way back` (`button[data-tt-back="all"]`), and no `button[data-tt-back="fold"]`. Inside `.mc-tt-scroll`, the column headings (`.mc-tt-head`, left to right, read as `innerText`) are `data-col` `earlier` (`EARLIER`, `folded away`), `last-done` (`LAST DONE`, `what came right before`), `now` (`NOW`, `in progress`), `ahead-1` (`NEXT IN LINE`, `waiting on one thing`) and `ahead-2` (`2ND IN LINE`, `waiting on two in a row`). One `.mc-tt-now` tint spans the `now` column, from 20px left of its heading, 276 wide. `.mc-tt-chains` reads `CHAINS OF TICKETS`. The bands (`.mc-tt-band`) come top to bottom with `data-chain` `#201`, `#211`, `#231`, `#221`. Their `.mc-tt-name`, type tag (`.mc-tt-type`) and `.mc-tt-count` read:
  - `Publish the tree block`, `feature`, `3 of 6 done · 1 in progress · 2 waiting · 1 leftover not started`
  - `Read the clock once per poll`, `bug fix`, `2 tickets · 1 needs you · 1 waiting`
  - `Record the poll time`, no type tag, `1 ticket in progress`
  - `Rename the report columns`, `refactor`, `All 2 done · finished <today>`; this band also has class `mc-tt-finished`.

  Each label (`.mc-tt-label`) is 226 wide, `position: sticky`, and holds a `.mc-tt-bar`. Save `tree-folded.png`.
- **Tiles.** Folded, the pane holds 8 tiles (`a.mc-tt-tile`). Read each one's `data-state`, chip (`.mc-tt-chip`), label (`.mc-tt-id`), title (`.mc-tt-title`), `href` and the `data-px` of its strip canvas:
  - `#203` `done`, `feature`, `factory#203`, `Lay out the rows`, `decay`
  - `#204` `progress`, `feature`, `factory#204`, `Draw the tiles`, `field`
  - `#205` `waiting`, `feature`, `factory#205`, `Draw the lines`, `static`
  - `#206` `waiting`, `feature`, `factory#206`, `Add the controls`, `static`
  - `#207` `not-started`, `leftover`, `factory#207`, `Fixes left by the review of #204`, no strip canvas
  - `#211` `needs-you`, `bug fix`, `factory#211`, `Read the clock once per poll`, `static`
  - `#212` `waiting`, `bug fix`, `factory#212`, `Show the poll time on Machine`, `static`
  - `#231` `progress`, no chip, `factory#231`, `Record the poll time`, `field`

  Each tile is 236 by 88 and its `href` is `ticket.html#t=maxharris1%2Ffactory%23<n>`. Only the `progress` strips (`#204`, `#231`) lack `data-still="true"`: theirs move, every other strip is still. `#204`, `#211` and `#231` sit in the `now` column, `#203` in `last-done`, `#205`, `#207` and `#212` in `ahead-1`, and `#206` in `ahead-2`. Save `tree-tiles.png`.
- **Piles.** Two piles show in the `earlier` column: `button.mc-tt-pile[data-chain="maxharris1/factory#201"]` in the first band and `[data-chain="maxharris1/factory#221"]` in the last, each reading `2`, `tickets done` and `Show one more day back`.
- **Lines and legend.** The pane holds `i.mc-tt-line` runs of kind `done` (2), `flow` (2), `wait` (1) and `leftover` (3), and three `i.mc-tt-arrow`s: `flow`, `wait`, `flow`. The first `flow` line starts at `#204`'s right edge at half its height, and its `flow` arrowhead (8 by 10) ends at `#205`'s left edge. The `flow` lines have a CSS animation and `background-image` in blue `rgb(122, 162, 247)`; the `wait` and `leftover` lines use `rgb(139, 147, 184)` with no animation. `.mc-tt-legend` reads `A tile is a ticket. The strip on top is green when it is done, moving while it is in progress and grey while it waits.`, then `the path already done`, `waiting for work in progress`, `waiting for something that is also waiting` and `fixes a review left behind`, with `.mc-tt-sample` kinds `done`, `flow`, `wait`, `leftover`.
- **One day back.** Click `◂ One more day back`. `.mc-tt-say` reads `Back to <today>. Scroll sideways.` The controls are `◂ One more day back`, `◂◂ All the way back` and `Fold the past ▸` (`button[data-tt-back="fold"]`). The headings are `earlier`, `day-0` (`<TODAY> · TODAY`, `3 done`), `now`, `ahead-1`, `ahead-2`, with no `last-done`. The `#221` pile is gone and the band shows tiles `#221` and `#222`, both `done`; the `#201` pile remains. `.mc-tt-scroll`'s `scrollLeft` is 276 and `#204` lies inside the scroll box.
- **All the way back.** Click `◂◂ All the way back`. `.mc-tt-say` reads `All the way back to <2 days ago>, where the oldest chain began. Scroll sideways.` Only `Fold the past ▸` remains. Three day headings show, `day-2` (`<2 DAYS AGO>`, `1 done`), `day-1` (`<YESTERDAY>`, `1 done`) and `day-0` (`<TODAY> · TODAY`, `3 done`), before `now`, `ahead-1`, `ahead-2`, and there is no `earlier` heading. No `button.mc-tt-pile` remains, the pane holds 12 tiles (`#201` and `#202` added as `done`), five `done` lines, and one `i.mc-tt-cap` ends the finished `#221` chain. The bounding box of `#204` lies inside the bounding box of `.mc-tt-scroll`, and so does the `now` heading. Save `tree-all.png`.
- **Fold.** Click `Fold the past ▸`. The page is back to the folded frame: the folded sentence, `more` and `all` controls, the `earlier` and `last-done` headings, and the pile `2 tickets done` back in the first band (`button.mc-tt-pile[data-chain="maxharris1/factory#201"]` inside its band's top and bottom). `scrollLeft` is 0.
- **Pile selection.** Click the `#201` pile. It does what `◂ One more day back` does: the sentence reads `Back to <today>. Scroll sideways.` and the `day-0` heading shows.
- **A poll keeps the state.** Set `.mc-tt-scroll`'s `scrollLeft` to 100 and keep a handle on `.mc-tt-scroll` (`page.evaluateHandle`). Wait for three more `/tickets-tree/status.json` responses. The kept node is still the page's `.mc-tt-scroll`, its `scrollLeft` is still 100, the sentence still reads `Back to <today>. Scroll sideways.` and the `day-0` heading still shows. Click `Fold the past ▸`.
- **Phone.** Set the viewport to 390x844 and reload. The tree draws in `.mc-tt-scroll.mc-tt-compact`, `document.documentElement.scrollWidth` is at most 390, each tile is 208 wide, there is no `.mc-tt-chains` heading, no band shows a `.mc-tt-type` tag, and each band's sticky `.mc-tt-label` is 62 high with its name and count line. The `now` heading starts 76px right of `.mc-tt-scroll`'s left edge and `#204` is inside the scroll box. The headings, bands, count lines, tiles and piles are the same as at 1440 wide. Save `tree-phone.png`. Set the viewport back to 1440x900.
- **Empty site.** Open `/tickets-tree-empty/tickets.html`, wait as in the first step, and click `tree` (it may already be pressed, because the view is remembered per origin). `.mc-tt-say` reads `Nothing in this project is in progress, waiting or finished in the last day.` and `.mc-tt-empty` reads `No chains to show`, then `When a ticket in this project is labelled ready, its chain appears here. Finished chains leave this view the day after they finish; the Table view keeps them.` The pane holds no `.mc-tt-scroll` and no `[data-tt-back]` control. Save `tree-empty.png`.
- **Default site.** Fetch `/status.json`: the object has a `tree` key (on the default seed it is `null`, because the feeder never polled). Open `/tickets.html`, wait for `document.readyState === 'complete'` and for `#link-text` to read `LIVE` or `STALE` (see Gotchas), and click `tree`. `#mc-tt` shows either `.mc-tt-scroll` with at least one `.mc-tt-band` or `.mc-tt-empty` reading `No chains to show`; on the default seed it is the empty state. Save `tree-default.png`.
- **Proof.** Collect browser events from before the first navigation, with the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`, and judge them after the journey with `python3 -B skills/factory/verify-factory/browser_errors.py --origin "http://127.0.0.1:${QA_LANE_PORT:-8787}" --read-only "$EVIDENCE/browser-events.json"`. It must exit `0`. Save `after-screenshot.png`, `browser-events.json`, and `pass-test-output.txt` in the evidence directory.

## Gotchas

- Never wait for Playwright `networkidle`, because `common_tail.js` polls `status.json` every 1500 ms.
- The tree is drawn in the browser from the polled snapshot; the server sends an empty `#mc-tt`. After clicking `tree`, wait for `.mc-tt-band` or `.mc-tt-empty` before reading the pane.
- The chosen view lives in `localStorage` (`mc-tickets-view`), shared by every site on the lane's origin. Pages opened after the first `tree` click open in Tree view; click `tree` anyway so the step does not depend on order.
- A poll that brings no change keeps the drawn nodes, so a kept handle on `.mc-tt-scroll` stays connected. A redraw replaces the pane, so re-query tiles after each control click.
- Column headings are upper-cased by CSS: `innerText` reads `NOW`, `textContent` reads `Now`.
- Day headings and the finished line follow the day `tickets.html` loaded in `America/New_York`, not fixed dates. Read them relative to today.
- Folded, `/tickets-tree/` has only two columns before Now, so the opening `scrollLeft` is 0 at 1440 wide.
- The two tree sites rewrite their snapshot each time `tickets.html` loads, so they read `LIVE` on every load. The default site's `#link-text` changes from `LIVE` to `STALE` 180 s after the lane's initial snapshot because the lane does not rewrite its `status.json`; a journey that reaches the default site later than that sees `STALE`, which is not a failure here.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `tests/fixtures/dashboard_tree/status.json`
- `tests/fixtures/dashboard_tree/empty.json`
- `docs/design/mission-control/tree-view/README.md`
- `lib/ticket_chains.py`
- `lib/dashboard_tree.py`
- `lib/dashboard_pages/tickets.py`
- `lib/dashboard_static/js/tickets.js`
- `lib/dashboard_static/js/tickets_tree_layout.js`
- `lib/dashboard_static/js/tickets_tree.js`
- `lib/dashboard_static/css/tickets_tree.css`
