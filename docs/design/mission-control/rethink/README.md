# Mission Control rethink: design packet

Start here. This folder is everything needed to build the redesigned dashboard in `maxharris1/factory`.
Max approved the design and gave the go to file its tickets on 2026-11-30.

It sits beside the 2026-11-13 packet in the parent folder. That packet built the dashboard that is live today.
This one replaces its layout and adds controls. The look, the type, the colours and the pixel animations do not change.

## What is in this folder

| File | What it is | How to use it |
|---|---|---|
| `README.md` | This file | Read first |
| `SPEC.md` | The design: principles, screens, addresses, every region and where its real data comes from | The source of intent. Read the section your ticket names |
| `STATUS.md` | Max's decisions, dated, and the ticket order | Wins over `SPEC.md` where they disagree |
| `FEASIBILITY.md` | Every control and data item checked against the code, with the function or table it rests on | Read your item's row before planning |
| `TICKETS.md` | The 26 tickets, their order and what each one leaves out | The issues carry the full briefs |
| `reference/artboards/*.dc.html` | The 16 approved mock-ups, as source | **Normative for look and motion.** Exact markup, inline styles, sizes, colours |
| `reference/artboards/canvas.json` | Board sizes | `w` is each board's design width |
| `reference/stand-in-renderer.html` | The small page that drew the stills | Only if you need to re-render an artboard |
| `screenshots/*.png` | One still of every screen, part and interactive state | Compare your build against these |
| `../reference/HOW-TO-READ-ARTBOARDS.md` | How the `.dc.html` format works | Read before opening an artboard |

The live canvas is public: https://claude.ai/artifact/Dqdn4JAyJLxS43p66knXUU
It is a JavaScript canvas app. Read layouts and values from the files here, not from the link.

## Rules of the road

1. **Match the artboard.** Same layout, spacing, colours, type, copy structure and animation behaviour. Copy numeric values from the artboard source. Do not round them or improve them.
2. **The artboards are mock-ups, not production code.** They run on a design-canvas runtime. Port the markup, the CSS values and the behaviour into `lib/dashboard_pages/` and `lib/dashboard_static/`, following the patterns the live pages already use.
3. **Real data only.** Every number, ticket id, title and model name on an artboard is a sample captured from the live dashboard on 2026-11-29. `SPEC.md` names the real source of each region. Text in square brackets on an artboard marks a fact the mock-up did not capture: build the real value, never the bracketed text.
4. **A dashed `+ NEW DATA` or `+ NEW CONTROL` tag is a design note, not part of the page.** It marks something the dashboard did not publish or accept when the design was drawn. Never render the tag. Build the tagged item only in the ticket that names it; until then leave it out, with no placeholder.
5. **The live dashboard keeps working.** New screens are built at new addresses (`SPEC.md` section 3). Do not change the markup, navigation or behaviour of `index.html`, `job.html`, `activity.html`, `efficiency.html`, `evals.html`, `health.html`, `settings.html` or `ticket.html` until the cutover ticket.
6. **The page stays read-only by default, redacted, and under its content security policy.** No external assets, no `data:` images, no new dependencies. Every string in the snapshot goes through `redact`. A control writes only through the server's existing lanes (`FEASIBILITY.md` section 1).
7. **Say how long it takes.** Every button that changes the factory shows the lane's latency in words and then shows queued, then applied or refused, with the factory's own refusal reason.
8. **Motion rules carry over.** One shared animation loop, a still frame under `prefers-reduced-motion`, no strip restart when a panel re-renders. They are tested in the live build; keep them passing.
9. **Phones.** Every screen wraps cleanly at 390 px wide. `FloorPhone`, `InboxPhone` and `TicketPhone` are drawn; the other screens stack their columns in reading order.

## Precedence

`STATUS.md` > `SPEC.md` > artboards for intent. Artboards win for every look and motion value.
Where an artboard and `FEASIBILITY.md` disagree about what a control does, `FEASIBILITY.md` wins: it was checked against the code.

## What was and was not verified

- Max reviewed the canvas visually over three rounds (2026-11-29 and 2026-11-30).
- The stills in `screenshots/` were rendered from the artboard source with `reference/stand-in-renderer.html` in headless Chrome, using the repo's fonts in `lib/fonts`. All 16 artboards and 7 extra interactive states rendered with no script error. Each still was looked at, and the layout faults that showed were fixed on the canvas before this packet was cut. If a still and the canvas disagree, the canvas and Max win.
- Stills cannot show motion. For timing, read the animation code in `PixelStrip.dc.html` and the live `lib/dashboard_static/js/pixelstrip.js`, which is the same engine.
- `FEASIBILITY.md` is a reading of the code at `main` `b926b3b`, with three follow-up checks at `84e8861`. Nothing in it was run.
- No production code was written for this packet.
