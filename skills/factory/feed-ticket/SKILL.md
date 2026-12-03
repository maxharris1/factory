---
name: feed-ticket
description: Write and file factory tickets matching the #204 feeder intake contract.
---

# Feed ticket

Write one self-contained ticket per deliverable under the `#204` contract.

## Headers

Required unfenced lines at top:
- `Risk: low | high` (never defaulted; `risk:high` label raises risk, never satisfies a missing `Risk:` line).
- `Plan first: yes | no`.
- `Depends on: none` (or `#N`, `owner/repo#N`, GitHub issue/PR URL).
- `Touches: path/a.py, path/b.py` (colon required; path locks and planning).

Optional:
- `Type: feature | bug-fix | refactoring | perf-issue` (case-sensitive; default `feature`).
- `Target branch: default` or plain branch (one unfenced line; stacking on an open PR also requires `Depends on:` for parent PR/issue).
- `Features: <id>` or `new:<id>` (`[a-z0-9][a-z0-9-]{0,63}`; needs `qa.verify` in `factory.md`).
- `Blocked by: #N` (alias for `Depends on:`).
- `Conflicts with: #N` (exclusive hold against an in-flight ticket).

## Sections

- `## Goal`. Desired outcome.
- `## Context & Anchors`. `file:line` refs and symbols.
- `## Acceptance criteria`. Observable items (>=1 non-ops builder item; numbered `ac-1`, `ac-2`, ...):
  - `qa:` (all `Features:`) or `qa(<id>):` (subset) for live QA; needs `Features:`.
  - `ops:` routes operator steps separately.
  - Put `qa:`/`ops:` first before prose (never `ac-1:` ahead of `qa:`/`ops:`).
  - Untagged items go to the reviewer.
  - SF-5 forbids `PR #N`, `pull request #N`, `/pull/N`, or other PRs' state; use `Blocked by`/`Conflicts with` (plain `#N` is allowed).
- `## Out of scope`. Exclusions (avoids `every`/`all`/`never` warnings).

## Scoping

- Stay `<400` lines (`<=296` raw before `1.35x` padding) and `<=5` criteria; split larger work.
- `plan:light` on 2-3 `Touches:` at `Risk: low` and `Plan first: no`; `plan:full` on `Plan first: yes`, `Risk: high`, or `>3` `Touches:`/named files; else `building`.

## Filing

- GitHub (`tickets: github`): `env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh issue create --repo <owner/repo> --title "..." --body-file ticket.md --label factory:ready`
- Linear (`tickets: linear`): create or move into `linear_state` as a trusted user (assigned if `linear_assignees` is set); zero GitHub issues or labels.

## Example

```markdown
Risk: low
Plan first: no
Depends on: none
Touches: lib/app.py, tests/test_app.py

## Goal
Reject negative values in `parse_timeout`.

## Context & Anchors
- `lib/app.py:12` defines `parse_timeout`.

## Acceptance criteria
- `parse_timeout(-1)` raises `ValueError`.
- `parse_timeout(0)` returns `0`.

## Out of scope
- Default timeout constants elsewhere.
```
