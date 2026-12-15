# Vision

[Guide](README.md) · Product owner · Revisit when the product boundary or definition of success changes.

A user should be able to state an outcome, see what changed and inspect evidence
that it works. Factory should deliver more independently verified outcomes per
unit of elapsed time, cost and human attention while keeping defects visible.

## What belongs in a ticket

State the user, desired end state, constraints and observations that would settle
the question. Leave implementation choices open unless a constraint requires one.
For visual work, preserve the reference, viewport and important interaction states
through every split. Each child must carry the part of the intent it implements.

For example, a request to keep a QA run understandable after evidence expires
should specify what a user can still identify, how they return to the run and
what must be unavailable. A screenshot of a healthy run cannot prove the expired
state. A test of the archive writer and a live check of the visible message answer
different questions. Link them to the same underlying requirement.

## How to judge a result

1. Can the user complete the intended journey in a representative isolated environment?
2. What evidence would disprove the claim? Include the most relevant failure state,
   persisted result, regression control or change of viewport.
3. Do the parts still work together on the integrated revision? Count the parent
   outcome once, even if many PRs contributed.
4. What did it cost, including unsuccessful attempts, waiting and human decisions?
   Record unknowns and look for later escapes before expanding a change.

Product owners and their designated drivers choose priorities and handle live
operations and deployment. Factory is responsible through the project's configured
finish line. Check [the program charter](../docs/initiatives/factory-intelligence/README.md)
and [evaluation protocol](../docs/initiatives/factory-intelligence/evaluation.md).
