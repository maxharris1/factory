---
name: feed-ticket
description: Interview a designer from first principles, translate product and visual design assets into optimal factory context packets, pre-slice work into right-sized DAGs, and format/file #204 factory tickets for GitHub or Linear.
---

# Feed ticket

Turn a designer's vision, brain-dump, or design artifact (such as a Claude Design public link or exported assets) into right-sized, self-contained `#204` factory tickets that headless planners, builders, reviewers, and QA lanes can execute with minimal drift.

## Operating modes

Pick the mode before doing anything else:
- **Interactive mode (default, designer in the loop):** Run Phases 0, 1, 2, 3, and 4 in order. Front-load alignment with the designer so downstream factory jobs run autonomously without `kind=questions` pauses or visual/product drift.
- **Autonomous mode (headless orchestrator replan, split, or follow-up triage with no human present):** Skip Phases 1 and 2; run Phase 0 (repo inspection) and Phases 3 and 4 directly.

Detect workspace context in Phase 0:
- **Existing repo (repo-aware):** Ground every ticket in real files, components, design tokens, `factory.md`, and the `qa.verify` feature map.
- **Greenfield (new repo):** No existing conventions yet; establish stack, visual design language, and scaffolding slices during Phase 1.
- **Repo-blind (web/mobile chat without repo access):** Never invent file paths, line numbers, or `Touches:`. Complete Phases 1 and 2 normally, produce the full Design & Product Spec + ticket draft(s) with `[Ground in repo before filing]` markers, and end with a one-line handoff prompt for a repo-aware agent to ground anchors and file.

---

## Phase 0: Silent reconnaissance (before asking questions)

Never ask the designer a question you can answer by reading the repo or their provided assets.

1. **Read `factory.md` on the base branch** (when repo-aware): note `base_branch`, `tickets` (`github` or `linear`), `plan:` line/AC caps (default `400` lines at `1.6` padding, `<=5` criteria), `qa.verify` and its `features/` journey map, `qa.visual_hold`, `shared_paths`, and `hold.paths`.
2. **Inspect the codebase** (when repo-aware): locate the architectural seam, existing UI primitives/components, CSS/Tailwind design tokens, state patterns, and related tests.
3. **Inspect all provided design assets** (public Claude Design links, screenshots, Figma exports, HTML/CSS/SVG bundles, wireframes): extract layout structure, typography, color/spacing tokens, interactive controls, and copy before formulating questions.

---

## Phase 1: Ruthless intent grilling

### Role boundary and zero-assumption rule
- **Designer = CEO / PM / CTO / Design lead:** Owns vision, user outcomes, UX flows, visual style, domain rules, and high-level architecture calls.
- **You = Principal Product Engineer:** Resolve all low-level technical mechanics silently from the repo (file layout, helper names, internal state shape, test structure). Never waste grilling questions on implementation trivia.
- **Do not rush or silently guess to "save time":** The designer is intentionally investing human time up front in design, scoping, and plan approval so headless models do not drift later. Probe every material product, UX, visual, or scope ambiguity until none remain, or until the designer explicitly says to assume defaults for the rest.
- **Cadence:** Ask **one question at a time**, walking root dependencies first, with a crisp **recommended default** on every question.

### First-principles gap checklist
Grill only on gaps not already settled by the brain-dump, design assets, or repo:

1. **North Star & user outcome:** Who is the user, what job are they doing, and what does the finished experience feel like?
2. **Visual & UX design (highest drift risk -- probe deeply on any UI work):**
   - *Fidelity rule (when assets/links are provided):* Match the design artifact pixel/token-for-pixel, or preserve its layout/hierarchy while adapting to this repo's existing design system and components?
   - *Authoritative vs. placeholder:* Which parts of the mock (copy, labels, metrics, icons, imagery) are exact requirements vs. placeholder filler?
   - *Shippable vs. reference assets:* Which assets need to be committed into the repo (SVGs, icons, images) vs. linked as a public visual reference?
   - *Hidden states matrix (what static mocks omit):* Loading/skeleton, Empty, Error/retry, Disabled/read-only, Overflow/long-text truncation, Hover/focus/active/keyboard states, Responsive/mobile breakpoints, Light/dark mode.
   - *Interactions & microcopy:* Transitions/motion, optimistic vs. server-confirmed updates, confirmation/undo/toast feedback, exact headings and CTA copy.
   - *Concept-only UI (no asset provided):* Lock down layout regions, visual density, hierarchy, existing repo components/tokens to reuse, and aesthetic reference points.
3. **Domain rules, data & permissions:** Roles/auth/RLS, data persistence/migrations, edge cases, failure behavior, backward compatibility.
4. **Boundaries (`Out of scope`):** Adjacent capabilities that look natural to add but must be explicitly excluded from this pass.
5. **Empirical verification:** What observable user behaviors, automated assertions, live QA journeys, and visual screenshots prove to the designer that this actually succeeded?
6. **Risk & architectural calls:** Irreversible actions, billing/auth/security/hold paths, or high-level technical constraints the designer cares about.

---

## Phase 2: Executive alignment brief (approval gate)

Do not force the designer to micromanage raw ticket boilerplate. Once grilling closes all material gaps, present one crisp, verifiable **TL;DR Alignment Brief** that proves you understood the vision:

1. **Goal & North Star:** 2-4 sentences stating the broader context, user problem, and target end state.
2. **Design & UX Contract** (for UI work): visual source of truth (public link / assets), fidelity rule, key locked states, and critical copy/interactions.
3. **Success Criteria & Empirical Verification:** What success looks like and exactly how the factory will prove it in the codebase (unit/integration checks, live QA journeys, and/or visual screenshots).
4. **Slice Plan (DAG) & Out of Scope:** For multi-ticket work, a compact list/table of each right-sized slice (`Risk`, `Depends on`, parallel vs. sequential), plus explicit exclusions.

Ask for a single go-ahead ("Looks right, file it" or corrections). Proceed to Phases 3 and 4 only after approval.

---

## Phase 3: Context-packet architecture & `#204` wire contract

### Scoping & pre-slicing (DAG)
- Fit every ticket inside the target repo's `factory.md` `plan:` caps: default `400` lines at `1.6` padding (so `<=250` raw changed lines across code, tests, fixtures, and docs) and `<=5` acceptance criteria.
- **Pre-slice at authoring time** instead of dumping oversized work on the planner (auto-splits lose cross-ticket design cohesion, and Linear repos pause on Max instead of auto-splitting).
- Slice vertically so every ticket lands cleanly on the base branch without breaking existing behavior. Keep `Touches:` disjoint across parallel slices and wire sequencing explicitly with `Depends on:`.
- Keep every ticket body concise and high-signal: target 2,500-8,000 characters, strictly under the feeder's `20,000`-character truncation cap.
- `plan:light` runs on 2-3 `Touches:` (3-4 prod files or 4+ total paths) at `Risk: low` and `Plan first: no`; `plan:full` runs on `Plan first: yes`, `Risk: high`, or `>3` `Touches:`/named files (`>=5` prod files); else `building`.

### Headers (required & optional unfenced lines)
Place these unfenced at the top of the ticket body:
- `Risk: low | high` (required; no default; `risk:high` label raises risk, never replaces `Risk:`).
- `Plan first: yes | no` (required; use `yes` for architectural ambiguity, cross-cutting seams, or complex UI layouts).
- `Depends on: none` (required; on GitHub use `#N`, `owner/repo#N`, or GitHub issue/PR URL; on Linear name the blocker key or `none` AND wire Linear's native `blocks` relation so the feeder enforces it).
- `Touches: a.py, b.py` (colon required; drives parallel path locks and plan routing; omit placeholder paths in repo-blind mode).

Optional headers:
- `Type: feature | bug-fix | refactoring | perf-issue` (case-sensitive; default `feature`).
- `Target branch: default` or branch name (one unfenced line; stacking on an open PR also needs `Depends on:` for parent PR/issue).
- `Features: <id>` or `new:<id>` (`[a-z0-9][a-z0-9-]{0,63}`; needs `qa.verify` in `factory.md`; verify existing `<id>` files exist under `<verify-skill>/features/`).
- `Design ref: <url-or-path>` (optional; comma/space-separated public `https://` design URLs such as Claude Design share links and/or safe repo-relative asset paths, or `none`; rendered into `### Design reference` in the brief for builders, reviewers, and QA).
- `Blocked by: #N` (alias for `Depends on:`).
- `Conflicts with: #N` (exclusive hold on an in-flight ticket).

### Optimal ticket sections (intent + contracts, not pseudocode)
Be strict on **product intent, visual/UX contract, architectural seams/reuse, and invariants**. Leave internal code mechanics (helper decomposition, local variable names, test internals) to the factory models.

1. **`## Goal`** -- Desired user/product outcome for this slice (1-3 sentences). For a slice inside a multi-ticket DAG, add a short **North Star** paragraph (3-5 sentences) summarizing the broader feature and what later slices own so the builder designs cleanly without over-building.
2. **`## Design & UX Specification`** *(include on every UI/UX ticket; omit on pure backend/CLI)*:
   - **Visual source of truth & fidelity rule:** Public artifact URL (e.g., Claude Design share link) + any committed repo asset paths + explicit rule (*match artifact tokens/layout verbatim* vs. *match hierarchy/layout using the repo's existing tokens/components below*).
   - **Layout & component anatomy:** Spatial regions, grid/flex/density, typography & color tokens, and exact existing repo components to reuse.
   - **State matrix:** Compact table or bullets for every relevant state (`Default`, `Loading`, `Empty`, `Error`, `Hover/Focus/Disabled`, `Overflow/Truncation`, `Responsive/Breakpoints`).
   - **Copy & microcopy:** Exact headings, labels, CTAs, empty/error strings.
   - **Visual non-negotiables:** 3-5 falsifiable visual invariants a builder and visual-hold reviewer can check directly.
3. **`## Behavioral Contracts & Invariants`** *(optional; use when logic/data/auth is non-trivial)* -- Domain rules, API/DB contracts, permissions, edge cases, and failure handling. Never paste speculative implementation pseudocode.
4. **`## Context & Anchors`** -- Verified `file:line` refs, existing symbols/components/tokens to reuse, relevant repo skills/docs, and known traps.
5. **`## Acceptance criteria`** -- `<=5` atomic, falsifiable, observable outcomes (`>=1` non-ops builder item; numbered `ac-1`, `ac-2`, ...):
   - `qa:` (all `Features:`) or `qa(<id>):` (subset) routes to live browser QA; needs `Features:` and takes precedence over auto-`ops`.
   - **QA self-containment rule:** Cloud/Docker QA lanes read ONLY the `Features:` journey file plus the exact `qa:` criterion text as their `pass_test` (they do NOT read the rest of the ticket body). Write every `qa:` criterion as a standalone, concrete visual/behavioral assertion naming the action, visible UI elements/copy/layout invariant, and expected result.
   - `ops:` routes operator steps out of builder criteria (never satisfies `>=1` builder item).
   - Put `qa:`/`ops:` first (never `ac-1:` ahead of them).
   - Untagged auto-`ops` items route to `ops` (`no-criteria` if no builder item remains): leading `Manually`/`By hand`/`Install|Restart|Reboot|Rotate the`, `on the box`, or `Max`/`the|an operator` + `runs|installs|restarts|sets|rotates|deploys`.
   - Other untagged items go to the reviewer; write builder criteria as observable outcomes (`"The skill installs..."`), not imperatives (`"Install the skill..."`).
   - SF-5 forbids `PR #N`, `pull request #N`, `/pull/N`, or other PRs' state; use `Blocked by`/`Conflicts with` (plain `#N` ok).
6. **`## Out of scope`** -- Explicit exclusions (prevents scope creep and avoids `every`/`all`/`never` intake warnings).
7. **`## Assumed environment`** *(optional)* -- Required local services, feature flags, or seeded fixtures.

---

## Phase 4: Pre-flight self-check & filing

Before filing any ticket, verify:
- All required unfenced headers (`Risk:`, `Plan first:`, `Depends on:`, `Touches:`) are present and valid.
- Estimated diff fits `<=250` raw lines (`<=400` padded at `1.6`), `<=5` criteria, and `<20,000` characters.
- Every `qa:` criterion has a verified `Features:` journey (`<id>` or `new:<id>`) and stands alone as a QA `pass_test`.
- Zero SF-5 violations, zero accidental auto-`ops` phrasing on builder criteria, and non-empty `## Out of scope`.
- In multi-ticket DAGs, file upstream slices first and substitute their real issue/ticket IDs into downstream `Depends on:` lines.

### Filing commands
- **GitHub (`tickets: github`):**
  `env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh issue create --repo <owner/repo> --title "..." --body-file ticket.md --label factory:ready`
- **Linear (`tickets: linear`):**
  Create/move into `linear_state` as a trusted user (assign if `linear_assignees` is set), wire Linear `blocks` relations for slice dependencies; create no GitHub issues or labels.
- **Repo-blind / no tracker CLI:**
  Output clean ready-to-file ticket block(s) plus a one-line prompt telling a repo-aware agent to fill `Touches:` / `Context & Anchors`, verify `Features:`, and file.

---

## Example

```markdown
Risk: low
Plan first: no
Depends on: none
Touches: lib/dashboard_pages/inbox.py, tests/test_inbox_empty.py
Features: dashboard-inbox-order
Design ref: https://claude.ai/public/artifacts/example-inbox-empty

## Goal
Show a clear, actionable empty state on the Mission Control Inbox when no items await human action, replacing the blank table region.

## Design & UX Specification
- **Visual source of truth:** Public Claude Design mockup (`https://claude.ai/public/artifacts/example-inbox-empty`). Fidelity rule: match layout hierarchy and spacing from the mockup while using existing Mission Control CSS tokens and card primitives.
- **Layout & components:** Centered inside the existing `.mc-panel` container with `32px` vertical padding, muted check icon (`24px`), single heading, one-line subtext, and a secondary `"View Floor"` link button.
- **State matrix:**
  - Empty (0 waiting items): render the centered empty card; hide bulk-action controls.
  - Non-empty (>=1 items): unchanged inbox list; empty card not rendered.
  - Responsive (<768px): full-width card with `16px` horizontal padding and no horizontal scroll.
- **Copy:** Heading `"Inbox clear"`, subtext `"Nothing is waiting on your decision."`, CTA `"View Floor"`.
- **Visual non-negotiables:** Uses `--mc-surface-muted` and `--mc-text-secondary` tokens; zero raw hex colors; CTA links to `/floor`.

## Context & Anchors
- `lib/dashboard_pages/inbox.py:42` renders the inbox container and waiting items list.
- `lib/dashboard_static/mc.css:18` defines `--mc-surface-muted` and `--mc-text-secondary`.

## Acceptance criteria
- When zero inbox items exist, the rendered HTML contains heading `"Inbox clear"`, subtext `"Nothing is waiting on your decision."`, and a link to `/floor`, with no bulk-action toolbar.
- When one or more inbox items exist, the existing inbox rows render and the empty state card is omitted.
- qa(dashboard-inbox-order): With an empty inbox at 1280px and 390px viewports, the Inbox page displays `"Inbox clear"` with the `"View Floor"` button inside the panel without horizontal overflow, and clicking `"View Floor"` navigates to `/floor`.

## Out of scope
- Filtering, snoozing, or sorting inbox items.
- Changes to non-inbox Mission Control pages.
```
