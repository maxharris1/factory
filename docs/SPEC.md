# Factory specification, plan and to-do

The specification now lives in seven guides under [architecture/](architecture/).
Each row links a section of the specification to the guide or archive file that holds it.
Frozen history, such as the first plan and the decision log, is in the archive.

| Section | Heading | File |
|---|---|---|
| Preamble | [Overview, roles and repo layout](architecture/overview.md#overview-roles-and-repo-layout) | [architecture/overview.md](architecture/overview.md) |
| 1 | [1. Goals](architecture/overview.md#1-goals) | [architecture/overview.md](architecture/overview.md) |
| 2 | [2. Non-goals](architecture/overview.md#2-non-goals) | [architecture/overview.md](architecture/overview.md) |
| 3 | [3. Roles](architecture/overview.md#3-roles) | [architecture/overview.md](architecture/overview.md) |
| 4 | [4. Ticket lifecycle and transitions](architecture/statechart.md#4-ticket-lifecycle-and-transitions) | [architecture/statechart.md](architecture/statechart.md) |
| 4.1 | [4.1 States](architecture/statechart.md#41-states) | [architecture/statechart.md](architecture/statechart.md) |
| 4.2 | [4.2 Dispatcher transition table](architecture/statechart.md#42-dispatcher-transition-table) | [architecture/statechart.md](architecture/statechart.md) |
| 4.2.1 | [4.2.1 QA runs (issue #763)](architecture/qa.md#421-qa-runs-issue-763) | [architecture/qa.md](architecture/qa.md) |
| 4.2.2 | [4.2.2 The QA worker (issue #784)](architecture/qa.md#422-the-qa-worker-issue-784) | [architecture/qa.md](architecture/qa.md) |
| 4.3 | [4.3 Invariants, and where they live now](architecture/statechart.md#43-invariants-and-where-they-live-now) | [architecture/statechart.md](architecture/statechart.md) |
| 4.4 | [4.4 Target branches and stacked tickets (issue #1447)](architecture/statechart.md#44-target-branches-and-stacked-tickets-issue-1447) | [architecture/statechart.md](architecture/statechart.md) |
| 5 | [5. Handoff comment format](architecture/handoff-format.md#5-handoff-comment-format) | [architecture/handoff-format.md](architecture/handoff-format.md) |
| 6 | [6. `factory.md` schema](architecture/config.md#6-factorymd-schema) | [architecture/config.md](architecture/config.md) |
| 6 | [Required YAML fields](architecture/config.md#required-yaml-fields) | [architecture/config.md](architecture/config.md) |
| 7 | [7. `orch.yml` schema](architecture/config.md#7-orchyml-schema) | [architecture/config.md](architecture/config.md) |
| 7 | [QA storage and evidence intake](architecture/qa.md#qa-storage-and-evidence-intake) | [architecture/qa.md](architecture/qa.md) |
| 7 | [QA evidence page](architecture/qa.md#qa-evidence-page) | [architecture/qa.md](architecture/qa.md) |
| 7 | [QA receipts audit](architecture/qa.md#qa-receipts-audit) | [architecture/qa.md](architecture/qa.md) |
| 7 | [`grok_bot` routing](architecture/routing.md#grok_bot-routing) | [architecture/routing.md](architecture/routing.md) |
| 7 | [Intake and feeder ranking](architecture/routing.md#intake-and-feeder-ranking) | [architecture/routing.md](architecture/routing.md) |
| 7 | [Project devices](architecture/routing.md#project-devices) | [architecture/routing.md](architecture/routing.md) |
| 8 | [8. Review and merge rules](architecture/handoff-format.md#8-review-and-merge-rules) | [architecture/handoff-format.md](architecture/handoff-format.md) |
| 9 | [9. Failure handling](architecture/statechart.md#9-failure-handling) | [architecture/statechart.md](architecture/statechart.md) |
| 10 | [10. Security](architecture/security.md#10-security) | [architecture/security.md](architecture/security.md) |
| 11 | [11. Measuring and evals](architecture/overview.md#11-measuring-and-evals) | [architecture/overview.md](architecture/overview.md) |
| 12 | [Phase 1](archive/SPEC-checklists-2026-11.md#12-phase-1) | [archive/SPEC-checklists-2026-11.md](archive/SPEC-checklists-2026-11.md) |
| 13 | [13. Phase 2 (later add-ons)](architecture/routing.md#13-phase-2-later-add-ons) | [architecture/routing.md](architecture/routing.md) |
| 14 | [Aut0 cleanup (summary)](archive/SPEC-checklists-2026-11.md#14-aut0-cleanup-summary) | [archive/SPEC-checklists-2026-11.md](archive/SPEC-checklists-2026-11.md) |
| 15 | [15. Repo layout](architecture/overview.md#15-repo-layout) | [architecture/overview.md](architecture/overview.md) |
| 16 | [16. Open questions](architecture/overview.md#16-open-questions) | [architecture/overview.md](architecture/overview.md) |
| 17 | [To-do checklist](archive/SPEC-checklists-2026-11.md#17-to-do-checklist) | [archive/SPEC-checklists-2026-11.md](archive/SPEC-checklists-2026-11.md) |
| Decision log | [Decisions on 2026-11-10 (ET)](archive/SPEC-decisions-2026-11-10.md#decisions-on-2026-11-10-et) | [archive/SPEC-decisions-2026-11-10.md](archive/SPEC-decisions-2026-11-10.md) |

## Archive

- [archive/PLAN-2026-11.md](archive/PLAN-2026-11.md): the draft plan of 2026-11-10.
- [archive/SPEC-decisions-2026-11-10.md](archive/SPEC-decisions-2026-11-10.md): the November 2026 decision log, frozen since `docs/decisions/` took over.
- [archive/SPEC-checklists-2026-11.md](archive/SPEC-checklists-2026-11.md): the Phase 1, Aut0 cleanup and to-do checklists.
