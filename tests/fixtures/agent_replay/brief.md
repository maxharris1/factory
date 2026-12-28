# Build job

You are the builder for one small ticket. The current directory is the ticket's checkout.
Factory's skills are under `{{factory}}`. Use these absolute paths, not a path in the checkout.

## Read first

- `{{factory}}/skills/factory/factory-builder/SKILL.md`
- `{{factory}}/skills/factory/headless-engineering/SKILL.md`
- `{{factory}}/skills/pstack/skills/tdd/SKILL.md`
- `{{factory}}/skills/pstack/skills/principle-prove-it-works/SKILL.md`

This is a rehearsal. Leave your changes in the working tree. There is no remote, so do not
commit, push, open a PR or post a handoff. Do not spawn helpers.

## Ticket

{{ticket}}

## Acceptance criteria

{{criteria}}

## Method

Make the change, run the tests with `python3 -m pytest -q`, and stop when the criteria hold.
End with one line for each criterion that says how you checked it.
