# Mission Control rethink: status

`STATUS.md` wins over `SPEC.md`, and both win over the artboards for intent.

## Max's decisions

2026-11-29, about 11:10 PM ET, before the first mock-up:

- The dashboard's jobs, in order: clear what waits on him, glance whether it is moving, follow one ticket's story. Tuning is tucked away.
- Desktop first, with phone variants.
- New data and new controls are allowed when flagged.
- Keep the aesthetic design language, the animations and the overall feel. Content and layout are open.

2026-11-30, 8:38 AM ET, on the first mock-up:

- Floor is the home screen. Its line section is slim and merged into the top bar.
- Why things wait belongs in the Inbox. Every inbox item, his and the driver's, shows exactly what is asked and the action to take.
- A backlog view of ready tickets not yet in the factory, with the dependency chain.
- Tickets keeps the board as a toggle beside the table.
- Machine must let him act on faults from the page, and is joined with Settings.
- Accounts go on every device. Sign-in covers every device that is missing it.
- A per-role control for which models do a job and in what ratio.

2026-11-30, 9:48 AM ET:

1. **Linear.** The dashboard never writes to Linear. GitHub tickets get the buttons; Linear tickets get a link that opens the issue.
2. **Routing.** Build the version on the canvas: ratios on build and review, an order on the other roles, one model per harness per role. No router change.
3. **Fix speed.** About 2 minutes for restart, drain and disable is acceptable.

2026-11-30, about 12:25 PM ET:

4. **Hold.** Build Hold at ship and Stop this job. No held state. A stopped ticket lands in the Inbox with Requeue, Hand off and Close.
5. **Idle slots on Floor.** Full tiles on desktop, as the live page draws them. A thin rail on phone.
6. **Cutover.** New screens are built beside the old ones. One final ticket switches.
7. **Design material.** Every ticket links the public canvas; builders work from this packet.
8. **Start.** File every ticket ready and let the feeder release them in order.
9. **Priority.** Normal. No urgent label.

2026-11-30, 12:32 PM ET: "go".

## Not in this design

Kept on a list, not ticketed: agent ask-skill fields (`recommend`, `know`), a history of slot use, revert tracking, a ratio on plan, two models of one harness against each other, a held state.

## Order of work

See `TICKETS.md`. Three lanes:

- **Snapshot** (`lib/dashboard.py`): D1 → D2 → D3 → D4.
- **Server** (`deploy/factory-dashboard-http.py`): S1 → A1 → A3 → A4 → A5 → A7, then A8 and A9.
- **Pages** (one module each): P1 first, then P2 to P11 side by side as their data lands.

Cutover (C1) is last.

## Changes after this packet was cut

None yet. Record them here, dated, with who decided.
