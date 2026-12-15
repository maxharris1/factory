# Decisions

[Guide](README.md) · Decision owner · Replace a recommendation when its evidence or contract changes.

These entries explain the design. Runtime configuration and approved decisions at
the target revision take precedence. Keep reversals traceable in Git.

## Preserve the original requirement through a split

**Scope** · Ticket authors and planners. Split for independent delivery. Carry
references, constraints and proof owners into each relevant child. Use a dependency
for a real prerequisite and a temporary conflict for incompatible concurrent edits.

**Reason** · A child can pass its own tests after losing the parent's design contract.
The [baseline and replay](../docs/initiatives/factory-intelligence/evaluation.md)
show how this happened. Revisit when the split format changes. A regression replay
must catch a missing reference or an unowned visible state.

## Keep independent evidence

**Scope** · Builders can verify their own work. A reviewer checks the change and
QA judges assigned behavior on the relevant revision. Preserve separate outcomes.

**Reason** · A passing happy path can coexist with a persistence or layout defect.
[Independent replay](../docs/architecture/qa-parity-proof.md) exercises both. Revisit
when proposing a different gate. Compare false passes, false rejections and escaped
defects on matched work before changing authority.

## Separate product defects from missing coverage

**Scope** · A code correction goes to the builder. A missing trusted scenario goes
to the brief owner. A mixed result retains both obligations. If a structured fix
delta is supplied, validate it against all required IDs. An unresolved obligation
stays visible.

**Reason** · Collapsing both into a code retry wastes a round and can hide missing
proof. Check the [review instructions](../lib/brief/review.py) and
[handoff rules](../lib/handoff_check.py). Revisit when ownership or evidence
requirements change. Test both finding orders and a deliberately omitted ID.

## Keep knowledge scoped and correctable

**Scope** · A project observation needs a source, revision, evidence and owner.
Preserve lineage when corrected. Shared guidance requires separate review.

**Reason** · Similar wording or the same ticket number can occur in unrelated
projects. [Promotion](../lib/knowledge_promotion.py) groups repeated, in-force
observations and rejects conflicting candidates. Repetition alone cannot approve
a lesson. Revisit on project binding, trust or contract changes. Verify that
expired, superseded and foreign claims stay out of the role packet.

## Measure before changing routing

**Scope** · Keep challengers measurable. Decide by independently verified outcomes
and cost within comparable assignments. Treat an allocation ratio as an experiment
until the owner adopts it.

**Reason** · A high approval rate can reflect easy assignments or a lenient reviewer.
Use [the routing report](../scripts/route_trial_report.py) and the
[evaluation protocol](EVALUATIONS.md). Revisit when provider versions, assignment,
work mix or environment change.

## Recording another decision

Give the decision a stable heading. State its scope, responsible role, rationale,
source, counterexample and revisit trigger. When superseding it, link its replacement
and record why the old evidence no longer applies.
