# Factory knowledge base

Factory turns a prioritized ticket into a verifiable change. Start with the question
you need to answer. Read the linked source at the revision you are working on.

| Question | Start here | Maintainer |
| --- | --- | --- |
| What does success mean for the user? | [Vision](VISION.md) | Product owner |
| Where does an agent receive its instructions and evidence? | [Architecture](ARCHITECTURE.md) | Component owner |
| Why did we choose this? What would change the decision? | [Decisions](DECISIONS.md) | Decision owner |
| Which result would justify the next investment? | [Roadmap](ROADMAP.md) | Orchestrator |
| How can we tell whether a change helped? | [Evaluations](EVALUATIONS.md) | Evaluation owner |
| What can I check safely, and who has the missing evidence? | [Operations](OPERATIONS.md) | Operator |
| How do I collect and seal a stage-series study? | [QA stage series](QA_STAGE_SERIES.md) | Operator |

## Keep it useful

The author updates the relevant page in the **same PR** when a durable behavior,
decision, interface, measurement definition or responsibility changes. Reviewers
check the cited source and the previous claim. If the change only implements an
existing contract, leave the guide alone. Keep each fact on one page and link to it.

For example, changing how QA chooses a runner affects architecture. Changing the
unit of a runner comparison also affects evaluations. A single timed-out run belongs
in a dated operational report. A confirmed recurring cause belongs in a regression
test and, if operators must act differently, operations.

- For a changed decision, record its scope, reason, evidence and revisit trigger.
  Link the replacement and retire the earlier recommendation.
- Keep measurements in dated reports with a cutoff, revision and denominator.
  Never paste transcripts, credentials, host details, session links or private data here.
- Check local links with `env -u ORCH_DB python -m pytest -q tests/test_project_guide.py`.
  Then run the tests for the changed behavior. A link check cannot validate a claim.

## Authority and scope

This guide applies to this repository. [Factory configuration](../factory.md),
applicable path policies, the approved ticket and the active role contract govern work.
If they disagree with a page, flag the discrepancy and verify the trusted revision.
The guide cannot grant an approval or substitute for a verification receipt.

Other projects keep their own briefs and knowledge. A versioned guide can be shared
with a new chat by reference. It does not populate the dispatcher's operational store.
