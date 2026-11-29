# #1833: Routing shares editor

- **Decision:** Let Max set, from the dashboard, which harnesses may build and review, what share of builds and reviews each one draws, and whether each one's builds lean toward harder or easier tickets. A saved override replaces the tracked shares in `config/routing.yml` until Max resets it.
- **Max's words:** "Can a long-term fix to be to allow us to configure the model preference selection algorithm from the UI, ideally for each model type? We can select the allowed roles and percentage distribution across those roles, all adding up to a hundred."
- **When:** 2026-11-27, 7:30 PM ET, by Max.
- **Source:** https://github.com/maxharris1/factory/issues/1833 (plan https://github.com/maxharris1/factory/pull/1927#issuecomment-7236736088). #1928 to #1943 built the editor, and #1944 documents it.

## Where it lives

The editor is a net-new Routing shares panel on the System page, beside the read-only Role routing table. The Role routing panel is unchanged. A save applies at the next settings pass, with no restart. The panel posts `{target: "routing", op, expect, value}` to `POST /api/settings`, and `orch settings apply`, which `deploy/self-heal.sh` runs at each settings pass, applies it through `lib/routing_settings.py`. It reads no `machines.yml`, takes no claim lock and restarts nothing.

## The override

`lib/routing_settings.py` keeps one append-only table, `routing_audit`, in `orch.db`. Every save, reset and refusal adds one entry. The live override is the newest applied `save`, and its id is the override's version. An applied `reset`, or no applied entry at all, means the tracked shares in `config/routing.yml`. Nothing ever writes `config/routing.yml`.

A save sets, for each harness, a build share and a review share as whole percentages, an on or off toggle for each role, and a difficulty preference for its builds. The build shares of the harnesses turned on must total 100, and so must the review shares.

The shares reach only repos whose `factory.md` has a `routing:` block. A change applies to the next ticket routed for the first time. A ticket already routed keeps its route, a fix or re-build follows the build route stored on its ticket, and a plan runs on the harness that builds its ticket. The guards and the cross-family review rule still apply to whichever harness is drawn.

## How the draw works with several harnesses

Each role draws once per ticket, seeded by `sha256("<repo>#<ticket>:<role>")`, so the same ticket always gets the same value from 0 to 1.

1. Under an override, a harness outside the ticket's pool is dropped, and the remaining build shares are rescaled to total 100%.
2. Each harness gets a chance. The chances are laid end to end from 0, and the harness whose range holds the value is drawn. A value past every range takes the list order.
3. A review entry in the builder's family gets no range. Every other review entry gets `share / (1 - c)`, where `c` is the build chance taken by its family, so its long-run review share stays near `share` even though it never reviews its own family's builds.
4. If the review chances pass 1 in total, they are scaled down to total 1.

A drawn harness still goes through the guards in `docs/decisions/1830-gemini-shares.md`. The job detail's `routing.sample` records each draw with `shares_version`, the override's version or `defaults`, and `off`, the harnesses turned off for that role.

## What a toggle does

Turning a harness off removes it from that role's pool, so it is not a fallback either. A harness that is on with a share of 0 never wins the draw but stays a fallback in the list. A save that would leave a pool with no harness on is refused with `empty-pool`.

## What each difficulty preference does

The preference tilts builds only. A ticket's `weight` runs from 0.5 to 2.0, from its risk, plan-first line, touched paths and type, and 1.25 is the reference mean.

- `hard` (`prefer hard`): the build chance is `share * weight / 1.25`, so harder tickets draw this harness more often.
- `any` (`any`): the harness splits what the leaning harnesses leave, in proportion to its share.
- `easy` (`prefer easy`): the build chance is `share * (2.5 - weight) / 1.25`, so easier tickets draw this harness more often.

If the leaning chances pass 1 in total, they are scaled down to total 1 and the `any` harnesses get nothing for that ticket. The tracked defaults lean every share toward `hard`.

## Refusal reasons

A refused request changes nothing. It adds a `routing_audit` entry with the code and never the request's value, and the panel's Recent changes list shows it.

- `bad-shape`: the change was not a set of harness settings.
- `unknown-role`: a harness setting names something other than build, review or difficulty.
- `unknown-difficulty`: a difficulty is not hard, any or easy.
- `bad-share`: a share is not a whole number from 0 to 100.
- `unknown-harness`: a harness is unknown, or has no seat for a role it was given.
- `empty-pool`: a routing pool would have no harness on.
- `build-total`: the build shares do not total 100.
- `review-total`: the review shares do not total 100.
- `no-cross-family-reviewer`: a builder would have no reviewer from another model family.
- `changed`: another change was saved after the page loaded, so the version it expected no longer holds.
- `not-approver`: the actor is not `dashboard.settings.approver`.
- `no-routing-config`: `config/routing.yml` could not be loaded.
- `no-orch-db`: the orchestrator database is not available.
- `routing-db`: the routing database could not be updated.

The served dashboard can also turn a request away before it is queued, for an expired session, a CSRF or origin mismatch or a malformed body. Those never reach the applier and add no `routing_audit` entry.

## When `config/routing.yml` changes under a saved override

Shares are keyed by harness, so a model change in `config/routing.yml` carries through. A harness newly listed for a role is off until Max turns it on, and the panel flags it `not in the saved override`. A harness that leaves a pool drops out of the draw, the others are rescaled, and the panel flags it `no longer in routing.yml`.

## Returning to the defaults

Reset to defaults appends a `reset` entry to `routing_audit`, and the next settings pass restores the tracked shares in `config/routing.yml`. Tickets routed after that draw from `defaults` again. Nothing ever writes `config/routing.yml`, so editing the tracked defaults is still a pull request.
