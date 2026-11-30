# Mission Control rethink: tickets

The issues carry the full briefs. This is the map. Filed 2026-11-30 on `maxharris1/factory`.

Each ticket lists its own `Depends on` line, so the feeder releases them in order. Tickets in one lane share a large file and run one after another; page tickets run side by side.

## Wave 1 · data and reads

| Code | Issue | Ticket | Risk | Depends on | Leaves out |
|---|---|---|---|---|---|
| D1 | #2229 | publish the driver's inbox in the snapshot | low | none | Any page change. An owner field on a waiting item, and the Let the driver decide and Take it actions. Changing how flags are raised or cleared. |
| D2 | #2230 | publish why each machine fault persists | low | D1 | Any page change. Any change to what self-heal decides or when it runs. Restart and update-code requests. |
| D3 | #2231 | publish the harness report by routing mix, with estimated cost | low | D2 | Any page change. Any change to routing or to how a draw is recorded. Naming a mix. |
| D4 | #2232 | publish three report measures | low | D3 | Any page change. A history of slot use. Tracking reverts. |
| S1 | #2233 | an endpoint that returns the exact ask on a waiting ticket | high | none | Any page change. Reading from Linear. Putting comment text in `status.json`. Any new action. |

## Wave 2 · screens, with the actions that exist today

| Code | Issue | Ticket | Risk | Depends on | Leaves out |
|---|---|---|---|---|---|
| P1 | #2234 | the new shell and its page addresses | low | none | The content of any new screen. Changing or removing a live page. The cutover. |
| P2 | #2235 | the Floor screen | low | P1 | The Pause intake button. Anything that waits on a person: that is the Inbox. Changing the Lanes page. |
| P3 | #2236 | the Inbox, what waits on Max | low | P1, S1 | The driver's tab. The stop options that are not actions today: Overrule the finding, Split on a stop, Change the criterion. Another round for all. Let the driver decide. Removing the cockpit from the live pages. |
| P4 | #2237 | the Inbox, what the driver is handling | low | P3, D1 | The Take it button. Any change to how the driver claims or finishes a wake. |
| P5 | #2238 | the Backlog screen | low | P1 | Label it ready and Run this next. Any write to Linear. Changing the feeder. |
| P6 | #2239 | the Tickets screen | low | P1 | Changing `job.html` or `activity.html`. The ticket detail screen. |
| P7 | #2240 | the Ticket screen, one ticket's story | low | P1, S1 | Stop this job and Hold at ship. Changing `ticket.html`. New telemetry. |
| P8 | #2241 | the Report screen | low | P1, D3, D4 | Changing `efficiency.html` or `evals.html`. Measuring slot use or reverts. |
| P9 | #2242 | the Machine screen, health and devices | low | P1, D2 | Restart, Update code and Hand it to the driver. Accounts, routing and rules. Changing `health.html` or `settings.html`. |
| P10 | #2243 | the Machine screen, accounts and rules | low | P9 | Sign in everywhere. The routing editor. Changing `settings.html`. |
| P11 | #2244 | the routing mix editor | low | P10, D3 | Editing model, effort or order. Naming a mix. A ratio on any role but build and review. Any change to the router. |

## Wave 3 · new controls

| Code | Issue | Ticket | Risk | Depends on | Leaves out |
|---|---|---|---|---|---|
| A1 | #2245 | the stop options as buttons | high | P3 | Changing what any option does. Another round for all. Let the driver decide. |
| A2 | #2246 | Another round for every repeat stop at once | low | P3 | A bulk form of any other action. A server-side bulk endpoint. |
| A3 | #2247 | label writes from the page for GitHub tickets | high | A1, P5, P7 | Any write to Linear. Creating labels. A hold at any step but ship. Changing what the feeder or the hold code does with a label. |
| A4 | #2248 | restart a component and update a device's code from the page | high | A3, P9 | A lane faster than the self-heal pass. Restarting a component over ssh as another account. Changing self-heal's own decisions. |
| A5 | #2249 | pass a waiting item between Max and the driver | high | A4, P4 | Changing what the driver does with a wake. Any new workflow state. A plan sentence written by the driver. |
| A6 | #2250 | sign an account in on every device that is missing it | low | P10 | Sign-in for a harness the broker does not support. Any change to the broker. |
| A7 | #2251 | choose the model, effort and order per role, and name a mix | high | A5, P11 | A ratio on any role but build and review. Two models of one harness on one role. Editing `config/routing.yml` from the page. |
| A8 | #2252 | pause intake | high | A7, P2 | Pausing one project. Stopping jobs. Draining devices. |
| A9 | #2253 | stop a running job | high | A8, P7 | A held state. Stopping every job on a device. A lane faster than the next poll. |

## Wave 4 · cutover

| Code | Issue | Ticket | Risk | Depends on | Leaves out |
|---|---|---|---|---|---|
| C1 | #2254 | switch to the new dashboard and remove the old pages | high | every P and A ticket | Any new feature. Any change to the snapshot. |

## Done means, for every screen ticket

- Matches its artboard at 1440 px wide and wraps cleanly at 390 px, with no horizontal scroll.
- Shows real snapshot data only: no sample value from the artboard, no bracketed placeholder text and no `+ NEW` tag is rendered.
- Under `prefers-reduced-motion` each pixel strip shows a still frame, and a strip does not restart when its panel re-renders.
- The page loads no external asset and passes the dashboard's existing content security policy tests.
- The live pages (`index.html`, `job.html`, `activity.html`, `efficiency.html`, `evals.html`, `health.html`, `settings.html`, `ticket.html`) render the same markup as before this change.

## Not ticketed

See `STATUS.md`, "Not in this design".
