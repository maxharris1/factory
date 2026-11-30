# Stills

One still frame of every approved screen, part and interactive state.

**How these were made.** Rendered from the artboard source in `../reference/artboards/` with
`../reference/stand-in-renderer.html` in headless Chrome, using the repo's fonts (`lib/fonts`). They are not exports
from the design canvas. Each is one frame taken about 2.5 seconds after load, so anything animated is caught mid-motion.
Colours are reduced to 256 to keep the files small. If a still and the canvas disagree, the canvas and Max win.

To render one again: serve a folder that holds `stand-in-renderer.html`, the two font files from `lib/fonts`, and the
artboards under `project/`, then open `stand-in-renderer.html?c=Floor`.

| File | Artboard | State | Width |
|---|---|---|---|
| `floor.png` | `Floor` | | 1440 |
| `inbox-yours.png` | `Main` | Yours, a repeat stop selected | 1440 |
| `inbox-yours-question.png` | `Main` | Yours, a question selected | 1440 |
| `inbox-yours-criterion.png` | `Main` | Yours, a disputed criterion selected | 1440 |
| `inbox-driver.png` | `Main` | The driver's tab | 1440 |
| `backlog.png` | `Backlog` | every project | 1440 |
| `backlog-filtered.png` | `Backlog` | filtered to one project | 1440 |
| `tickets-board.png` | `Tickets` | board | 1440 |
| `tickets-table.png` | `Tickets` | table | 1440 |
| `ticket.png` | `Ticket` | a ticket in a fix round | 1440 |
| `report.png` | `Report` | | 1440 |
| `machine.png` | `Machine` | one device out of reach | 1440 |
| `machine-accounts-routing.png` | `Settings` | routing on build | 1440 |
| `machine-routing-review.png` | `Settings` | routing on review | 1440 |
| `machine-routing-plan.png` | `Settings` | routing on plan, an ordered role | 1440 |
| `phone-floor.png` | `FloorPhone` | | 390, at 2x |
| `phone-inbox.png` | `InboxPhone` | | 390, at 2x |
| `phone-ticket.png` | `TicketPhone` | | 390, at 2x |
| `part-top-bar.png` | `TopBar` | Inbox current, pulse line on | 1440 |
| `part-status-line.png` | `StatusLine` | | 1440 |
| `part-slot-tile.png` | `SlotTile` | a fix round | 216, at 2x |
| `part-pixel-strip.png` | `PixelStrip` | | 600, at 2x |
| `part-new-tag.png` | `NewTag` | a design note, never built | 120, at 2x |

The dashed `+ NEW DATA` and `+ NEW CONTROL` tags in these stills are design notes. They are not part of any screen.

Stills cannot show motion. For timing and behaviour read `PixelStrip.dc.html` and the live
`lib/dashboard_static/js/pixelstrip.js`.
