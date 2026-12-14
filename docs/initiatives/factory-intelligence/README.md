# Factory Intelligence

## Definition of success

Verify more of the original product outcomes per unit of time, cost and human attention. Count a composed outcome once, account for failed and abandoned attempts, and report unresolved work. Speed and approval improvements have to survive independent verification, including a check for escaped defects.

The product owner and designated drivers set priorities and handle live operations and deployment. Factory's responsibility ends at verified delivery to its configured finish line. Tickets describe observable behavior and binding constraints. Implementation choices remain open unless there is an explicit constraint.

## Delivery plan

[Program index](roadmap.md) lists the implementation units, dependencies and temporary file conflicts. IDs identify planned work, not GitHub issue numbers. The initial pinned feed-ticket revision is separate from the implementation queue. [Evaluation protocol](evaluation.md) records the historical sample, replay and outcome checks.

| Release | Work | Evidence before calling it complete |
| --- | --- | --- |
| R0 | P00 ticket fidelity, P09 requirements | A lost obligation fails regression replay. Required references and owners reach the intended child and its brief. |
| R1 | P01 prompts, P02 measurement, P10 comparison foundations | Role and harness fixtures retain restrictions, proof and parseable handoffs. Matched outcomes and unknowns are visible. |
| R2 | P03 handoffs, P04 attribution, P08 recovery | A changed harness can finish a fix using scoped prior evidence. A moved head cannot reuse stale success. |
| R3 | P05 parity and P06 expert QA | An isolated product journey catches a planted persistence error and layout defect, distinguishes setup failure and provides reproducible evidence. |
| R4 | P07 knowledge and P11 identity | Knowledge is versioned, source-linked, correctable and private by scope. Independent QA is not anchored to a builder verdict. |
| R5 | P09 integrated acceptance, P10 comparisons, P11 onboarding | Rehearse existing and new projects, demonstrate integrated delivery, and report uncertainty and regression risk. |

Releases are review milestones. Work starts as soon as its actual prerequisites permit. No global release barrier. Where two tickets contend only for a file, use a temporary conflict in place of a completion dependency. Re-evaluate the remaining graph after a split or change of scope. Never mask a missing requirement by closing a child.

## Decisions and boundaries

- Keep issue and PR discussion as the human audit trail. Pin approved intent and preserve decision provenance. Route compact changes to workers, including remote jobs without dispatcher database access.
- A claim records project, ticket, owner, revision, observation and evidence. A stable project identity may explicitly bind several repos. A raw observation never becomes cross-project policy. Keep authored guidance in versioned Git, operational records in Factory's backed-up storage, and large evidence in its existing artifact store.
- Prefer the relevant pinned verification practice for each job. Preserve independent semantic review and fixed scenario judgment. Add exploratory work only inside an explicitly bounded, isolated lane.
- Use browser diagnostics and resettable test data. No production data access, new paid service, trust expansion, deployment, approval-policy or enforcement-mode change is authorized by this program. Respect the review boundaries in [factory.md](../../../factory.md).
- Keep P01 prompt-only. Deliver schema, selection, routing and state behavior changes as independently tested work. Follow the repository policy for migrations, locks, workflow state and held paths.
- Keep historical data and rollback instructions. Use additive readers, default-off experiments and measured adoption. Never silently weaken verification to improve a score.
