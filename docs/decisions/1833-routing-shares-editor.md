# #1833: Routing shares editor

- **Decision:** Let Max set, from the dashboard, which harnesses may build and review, what share of builds and reviews each one draws, and whether each one's builds lean toward harder or easier tickets. A saved override replaces the tracked shares in `config/routing.yml` until Max resets it.
- **Max's words:** "Can a long-term fix to be to allow us to configure the model preference selection algorithm from the UI, ideally for each model type? We can select the allowed roles and percentage distribution across those roles, all adding up to a hundred."
- **When:** 2026-11-27, 7:30 PM ET, by Max.
- **Source:** https://github.com/maxharris1/factory/issues/1833 (plan https://github.com/maxharris1/factory/pull/1927#issuecomment-7236736088). #1928 to #1943 built the editor, and #1944 documents it.

## Where it lives

The editor is a net-new Routing shares panel on the System page, beside the read-only Role routing table. The Role routing panel is unchanged. A save applies at the next settings pass, with no restart. The panel posts to `POST /api/settings`. A save sends `{target: "routing", op: "save", expect, value}`, and a reset sends `{target: "routing", op: "reset", expect}` with no `value`. `expect` is the version the page showed. `orch settings apply`, which `deploy/self-heal.sh` runs at each settings pass, applies the request through `lib/routing_settings.py`. It reads no `machines.yml`, takes no claim lock and restarts nothing.

## The override

`lib/routing_settings.py` keeps one append-only table, `routing_audit`, in `orch.db`. Every save or reset that reaches `lib/routing_settings.py` adds one entry, applied or refused. The live override is the newest applied `save`, and its id is the override's version. An applied `reset`, or no applied entry at all, means the tracked shares in `config/routing.yml`. Nothing ever writes `config/routing.yml`.

A save sets, for each harness, a build share and a review share as whole percentages, an on or off toggle for each role, and a difficulty preference for its builds. The build shares of the harnesses turned on must total 100, and so must the review shares.

## Which tickets the shares reach

The shares reach only repos whose `factory.md` has a `routing:` block, and only a side whose pool comes from `config/routing.yml`. A `go` that names `builder=` or `reviewer=` reads no override and takes no draw for either side. A side a `factory.md` slot overrides keeps that slot's pool and takes no draw. So a repo whose `factory.md` slot pins Gemini builds still builds on Gemini when only Claude is on for builds.

A change applies to the next ticket routed for the first time. A ticket already routed keeps its route, a fix or re-build follows the build route stored on its ticket, and a plan runs on the harness that builds its ticket. The guards and the cross-family review rule still apply to whichever harness is drawn.

## How the draw works with several harnesses

Each side whose pool comes from `config/routing.yml` draws once per ticket, seeded by `sha256("<repo>#<ticket>:<role>")`, so the same ticket always gets the same value from 0 to 1.

1. Under an override, a build entry for a harness outside the ticket's build pool is dropped, and the remaining build shares are rescaled to total 100% when they total more than 0. Review entries are not filtered by the review pool.
2. Each harness gets a chance. The chances are laid end to end from 0, and the harness whose range holds the value is drawn. A value past every range takes the list order, and `routing.sample` records the last entry as not picked, with a `skipped_reason` only when a guard or the cross-family rule supplies one for that entry.
3. A review entry in the builder's family gets a chance of 0. Every other review entry gets `min(1, share / (1 - c))`, where `c` is the total build chance of the harnesses in its family. When `c` is 1, the entry gets 1 if its share is above 0, and 0 otherwise. `c` is 0 for every family when the ticket has no build draw or a guard skipped the drawn builder, so each review chance is then its share, capped at 1. A ticket has no build draw when a `factory.md` slot sets its build pool.
4. If the capped review chances total more than 1, each is divided by that total.

Saved and tracked shares are targets, not the frequencies the factory reaches. A guard skip moves a build to another harness, and the review draw then corrects for no build chance at all. A review share is a target the draw can miss. A harness never reviews its own family's builds, so its long-run review share is at most the fraction of builds outside its family. A save of 80% Claude builds and 80% Claude reviews is valid, but Claude reviews at most about 20% of tickets. On a Gemini-built ticket with build chances of 0.8 for Claude, 0.1 for Codex and 0.1 for Gemini, and review shares of 80%, 10% and 10%, Claude's chance caps at 1, Codex's is about 0.11 and Gemini's is 0. After the scaling, Claude draws 0.9 and Codex 0.1. If `usage-held` skips a drawn Claude builder and the ticket builds on Codex, `c` is 0, so Claude's review chance stays at its share of 0.8.

When every review entry is in the builder's family, none is excluded. The chances are worked out as if the builder's family were another family, and the drawn harness is recorded as not picked with `skipped_reason: same-family`, unless a guard recorded its own reason first. The ticket then takes the review list order.

A drawn harness still goes through the guards in `docs/decisions/1830-gemini-shares.md`. `refused`, `signed-out` and `usage-held` apply to every drawn harness. `low-headroom` and `builds-in-flight` apply only to a harness with a `shares.<harness>` block in `config/routing.yml`, which sets its `min_headroom` and `max_builds_in_flight`. Today only Gemini has one, so a drawn Claude or Codex is never skipped for low headroom or builds in flight.

The job detail's `routing.sample` records each draw with `shares_version`, the override's version or `defaults`, and `off`, the harnesses turned off for that role.

## What a toggle does

Turning a harness off removes it from that role's `config/routing.yml` pool, so it is not a fallback there either. A toggle never removes a harness from a `factory.md` slot's pool or from a `go` that names it. A harness that is on with a share of 0 never wins the draw but stays a fallback in the list. A save that would leave a pool with no harness on is refused with `empty-pool`.

## What each difficulty preference does

The preference tilts builds only. A ticket's `weight` runs from 0.5 to 2.0, from its risk, plan-first line, touched paths and type, and 1.25 is the reference mean.

- `hard` (`prefer hard`): the build chance is `share * weight / 1.25`, so harder tickets draw this harness more often.
- `any` (`any`): the harness splits what the leaning harnesses leave, in proportion to its share.
- `easy` (`prefer easy`): the build chance is `share * (2.5 - weight) / 1.25`, so easier tickets draw this harness more often.

If the leaning chances pass 1 in total, they are scaled down to total 1 and the `any` harnesses get nothing for that ticket. The tracked defaults lean every share toward `hard`.

## Refusal reasons

A refused request changes nothing. Where it is recorded depends on how far it got. Every outcome, applied or not, is also one line in `<state dir>/settings-audit.jsonl`.

### Recorded in `routing_audit` and Recent changes

These come from `lib/routing_settings.py`. Each adds a `routing_audit` entry with the code and never the request's value, and the panel's Recent changes list shows it.

- `bad-shape`: the change was not a set of harness settings.
- `unknown-role`: a share setting or pool names an unsupported role.
- `unknown-difficulty`: a difficulty is not hard, any or easy.
- `bad-share`: a share is not a whole number from 0 to 100.
- `unknown-harness`: a harness is unknown, or has no seat for a role it was given.
- `empty-pool`: a routing pool would have no harness on.
- `build-total`: the build shares do not total 100.
- `review-total`: the review shares do not total 100.
- `bad-model`: a model name is invalid.
- `model-family-mismatch`: a model family cannot be resolved for its harness or conflicts with it.
- `bad-effort`: an effort must be low, medium, high, xhigh or max.
- `bad-name`: a mix name must be text of at most 120 characters without control characters.
- `duplicate-harness`: a role pool lists a harness more than once.
- `no-cross-family-reviewer`: a builder would have no reviewer from another model family.
- `changed`: another change was saved after the page loaded, so the version it expected no longer holds.
- `not-approver`: the actor is not `dashboard.settings.approver`.

### Recorded only in `settings-audit.jsonl`

These come from `orch settings apply` before or instead of `lib/routing_settings.py`. They add no `routing_audit` entry and never show in Recent changes. A missing `orch.db` is never created.

- `no-routing-config`: `config/routing.yml` could not be loaded. The result is `refused`.
- `no-orch-db`: the orchestrator database is not configured or does not exist. The result is `refused`.
- `routing-db`: the routing database could not be read or updated. The result is `failed`.
- `bad-keys`: the request did not carry exactly the keys its op takes, such as a reset that carries `value`. The result is `refused`.
- `bad-op`: the op is neither `save` nor `reset`. The result is `refused`.

The served dashboard can also turn a request away before it is queued, for an expired session, a CSRF or origin mismatch or a malformed body. Those never reach the applier and add no entry to either log.

## When `config/routing.yml` changes under a saved override

Shares are keyed by harness, so a model change in `config/routing.yml` carries through.

- A harness newly listed for a role is off for that role until Max turns it on. The panel flags it `not in the saved override` only when the override names no setting for that harness. A harness the override names, with no share for the newly listed role, is off with no flag.
- A builder that leaves the build pool drops out of the build draw, and the remaining build shares are rescaled to total 100% when they total more than 0. `routing.sample` keeps the saved share and records the rescaled chance. The panel flags it `no longer in routing.yml`. If the builder that left held the only share above 0, every remaining build chance is 0, nobody wins the draw and the ticket takes the build list order. `routing.sample` records the last remaining entry with its share and chance of 0, not picked, and with a `skipped_reason` only when a guard supplies one for that entry, such as `usage-held`, even though the ticket builds on another harness. If no build entry remains, every harness in the build pool is off, so the ticket is queued `stuck` with `no eligible candidate for role 'build'` and the harnesses turned off.
- A reviewer that leaves the review pool keeps its review share and its range in the draw, and the other review chances are not rescaled. When the value lands in its range, `routing.sample` records it as picked with no model, and the ticket takes the first eligible reviewer in the current review list among the harnesses turned on. The panel flags it `no longer in routing.yml`.

## Returning to the defaults

Reset to defaults appends a `reset` entry to `routing_audit`. From the next settings pass the draw uses the tracked shares of the current `config/routing.yml`, every harness listed for a role is on again and the drift flags clear. Tickets routed after that record `shares_version: defaults`. The tracked shares are not filtered by either pool, so a `shares:` block for a harness that has left a pool keeps its range in both draws. Nothing ever writes `config/routing.yml`, so editing the tracked defaults is still a pull request.
