---
name: journey-verifier
description: Hand a frozen user journey and its chosen recovery challenge to a fresh, independent tester as a bounded role packet, then read back its bounded report. Offline shadow evaluation only. Use when an operator explicitly asks to run a blind journey verification against an isolated local project build.
---

# Journey verifier

An operator runs this skill on purpose, in its own context. No lane brief, builder, reviewer or QA job reads it, and its result earns no production credit and changes no QA, approval, merge, retry or routing state.

## Inputs

- The verifier view from `lib/journey_case.py` `blind()` (#6984). Keep its `Provenance` with you and never pass it on: builder answers, diff commentary, review verdicts, prior QA, the model and any seeded fault stay outside the packet.
- The plan or skip from `lib/journey_challenge.py` `plan()` (#6985). A skip is passed through, never swapped for an easier challenge.
- An isolated local build of the project at the case's subject head, with outbound network blocked and only synthetic or explicitly supplied private local fixtures. Keep private fixtures and evidence out of Git.
- Optionally one permitted test identity from those fixtures.

Follow the Factory QA skill (`skills/factory/factory-qa/SKILL.md`, which points to `lib/brief/qa.py`) for boot, health check and evidence conventions. For the factory's own dashboard, use `skills/factory/verify-factory/SKILL.md`.

## Steps

1. Render the packet:

   ```python
   from lib.brief.journey_verifier import render
   packet = render(view, plan_or_skip, identity="<fixture identity>")  # identity=None when none is permitted
   ```

   `render` raises `PacketError` when a binding condition does not fit. Never trim the packet by hand. Narrow the case or challenge and freeze it again.
2. Start a fresh agent, or hand the packet to a person, with only the packet and the running local application. Give it no repository, ticket, PR or chat access.
3. Collect the JSON report it returns and read it:

   ```python
   from lib.brief.journey_verifier import read_report
   report = read_report(view, plan_or_skip, record)
   ```

   `read_report` raises `ReportError` for a wrong case, an unknown step, a remote or escaping proof path, a missing proof on an observed or contradicted step, unbounded text, a dependency fidelity that overstates the environment, a stopped step with no missing fact, `missing` or `advisory` that is not a list, a skipped challenge recorded as anything but its stopped `challenge` step, or any verdict, grade or score field.
4. Grade elsewhere. Compare the report with the planted expectation in `Provenance` only after the tester has finished.

## What the packet asks

- Attempt the journey on the actual local application, take the next step after the end state, and reload to confirm durable effects.
- Capture what a person could see before touching the view.
- Record contradictions as well as successes. Repeat suspected material harm with a clean control.
- Blame the change only against a comparable base. Treat opinion as advisory.
- Stop any step whose reset, dependency or test identity is missing, and list what was missing.
