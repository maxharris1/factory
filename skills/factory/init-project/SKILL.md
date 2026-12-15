---
name: init-project
description: Interview an owner about a new or existing product, inspecting supplied sources first, and draft a discovery record and a v1 project manifest. Use when someone wants to start or adopt a project in the factory.
---

# Init project

Turn an informal product description into a discovery record and a draft manifest for `lib/project_manifest.py`. Both are drafts the owner approves. Discovery grants no authority to register, publish or provision.

## Inspect first

Read every source the owner supplies before the first question: repo, docs, tracker, live app. For a registered repo, `import_registration` reads its orch.yml entry without changing it. Never ask what a source answers.

## Interview

The feed-ticket cadence:
- One question per turn, the most consequential open one first.
- Multiple choice, two to four options, the recommended one first with a one-line reason.
- Ask product calls only: who it serves, what it must do, what it must not. Fill technical fields from the sources and show them for approval.
- Stop when every section below is filled or listed as open.

## Output

The record has five sections: Vision, Users, Exclusions, Proof journeys, Open decisions.

Mark each claim `behavior:` (seen in code, a run or the live app, with its source) or `intent:` (what the owner wants). Never record intent as behavior.

Run `validate_manifest` against trusted settings and clear every finding before showing the manifest. A proof journey enters `verification.journeys` only once a feature map holds it. Never write a secret into either.

## Verification rehearsal

Give each project its own path, per pstack's create-verification-skill: a named feature, a reset, a cold launch, the action, a separate read of what persisted checked against a known value, and a negative control env that makes a known-bad build. Run `rehearse` from `lib/project_verification_check.py` at the revision and paste `onboarding_step(receipt)` into Proof journeys: the check, capability gaps and upkeep owner. Only `demonstrated` counts; it needs the printed check to replay the verdict, so a long payload needs the project's own `check`. A rehearsal cannot register a repo, enable a gate or count as a live delivery.

## Stop

Stop before any external action: creating a repo, editing orch.yml, filing tickets, labels, publishing, provisioning, or changing the owner's project. List each as an open decision for someone with that authority.

## Greenfield example

Owner: "A tool for my book club to vote on the next book." No repo yet.

```text
Q1: Who votes? 1. Members by invite (recommended: matches a closed club) 2. Anyone with a link
Vision: intent: members propose books and vote monthly.
Users: intent: club members; one organizer.
Exclusions: intent: no payments.
Proof journeys: intent: a member proposes a book and casts one vote.
Open decisions: create acme/book-vote and register it (owner).
```

```yaml
version: 1
project: {id: book-vote}
trusted_ref: main
repos: [{repo: acme/book-vote, base: main}]
product_source: {kind: doc, location: docs/vision.md}
tracker: {kind: github}
review: {owners: [alice]}
verification: {profile: none}
```

## Adoption example

Owner: "Adopt acme/shop-web; checkout should take gift cards." The repo is registered.

```text
Q1: Gift cards at launch? 1. Redeem only (recommended: checkout already takes card payments) 2. Sell and redeem
Vision: intent: checkout takes gift cards.
Users: behavior: guest and signed-in shoppers (routes/checkout.ts).
Exclusions: intent: no store credit.
Proof journeys: behavior: checkout (feature map).
Open decisions: enable Stripe gift cards (owner).
```

```yaml
version: 1
project: {id: repo:acme:shop-web}
trusted_ref: main
repos: [{repo: acme/shop-web, base: main}]
product_source: {kind: github, location: acme/shop-web}
tracker: {kind: github}
intake: {label: factory:ready}
review: {owners: [alice]}
verification: {profile: full-stack, journeys: [checkout]}
```
