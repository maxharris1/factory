---
name: feed-ticket
description: Write and file factory tickets matching the #204 feeder intake contract.
---

# Feed ticket

Write one self-contained `#204` ticket per deliverable.

## Headers

Required unfenced lines:
- `Risk: low | high` (no default; `risk:high` label raises risk, never replaces `Risk:`).
- `Plan first: yes | no`.
- `Depends on: none` (or `#N`, `owner/repo#N`, GitHub issue/PR URL).
- `Touches: a.py, b.py` (colon required; path locks and planning).

Optional:
- `Type: feature | bug-fix | refactoring | perf-issue` (case-sensitive; default `feature`).
- `Target branch: default` or branch name (one unfenced line; stacking on an open PR also needs `Depends on:` for parent PR/issue).
- `Features: <id>` or `new:<id>` (`[a-z0-9][a-z0-9-]{0,63}`; needs `qa.verify` in `factory.md`).
- `Blocked by: #N` (alias for `Depends on:`).
- `Conflicts with: #N` (exclusive hold on in-flight ticket).

## Sections

- `## Goal`. Desired outcome.
- `## Context & Anchors`. `file:line` refs and symbols.
- `## Acceptance criteria`. Observable items (>=1 non-ops builder item; `ac-1`, `ac-2`, ...):
  - `qa:` (all `Features:`) or `qa(<id>):` (subset) for live QA; needs `Features:` and takes precedence over auto-`ops`.
  - `ops:` routes operator steps out of builder criteria (never satisfies `>=1` builder item).
  - Put `qa:`/`ops:` first (never `ac-1:` ahead of them).
  - Untagged auto-`ops` items route to `ops` (`no-criteria` if no builder item remains): leading `Manually`/`By hand`/`Install|Restart|Reboot|Rotate the`, `on the box`, or `Max`/`the|an operator` + `runs|installs|restarts|sets|rotates|deploys`.
  - Other untagged items go to the reviewer; write builder criteria as observable outcomes (`"The skill installs..."`), not imperatives (`"Install the skill..."`).
  - SF-5 forbids `PR #N`, `pull request #N`, `/pull/N`, or other PRs' state; use `Blocked by`/`Conflicts with` (plain `#N` ok).
- `## Out of scope`. Exclusions (avoids `every`/`all`/`never` warnings).

## Scoping

- Fit the target repo's factory.md `plan:` line (default `400` lines at `1.6` padding, so `<=250` raw) and `<=5` criteria; split larger work.
- `plan:light` on 2-3 `Touches:` at `Risk: low` and `Plan first: no`; `plan:full` on `Plan first: yes`, `Risk: high`, or `>3` `Touches:`/named files; else `building`.

## Filing

- GitHub (`tickets: github`): `env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh issue create --repo <owner/repo> --title "..." --body-file ticket.md --label factory:ready`
- Linear (`tickets: linear`): create/move into `linear_state` as a trusted user (assign if `linear_assignees` is set); no GitHub issues/labels.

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
