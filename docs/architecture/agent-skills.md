# What a Factory job is asked to read

A Codex build and a Codex fix have the same installed skills. The fix skips the engineering guide and the comment agent file. Use the [stage table](#required-bytes-by-worker-harness) to compare the required files and bytes for each harness.

## What the counts mean

- **Installed** means available through the harness skill directory. [Preflight](../../lib/skill_preflight.py) distinguishes the installer set from the whole deployed tree in [skills.lock](../../skills/skills.lock). Local Claude installs also link pstack agents and docs. Installation and hash checks provide no evidence of agent reads.
- **Required** counts the full byte length of each file in the rendered [Skills section](../../lib/brief/skills.py), including the adapter. Paths resolve under the placed device's Factory checkout. The builder must read the comment agent file on a build even when the diff needs no comment pass. Upkeep has a separate instruction chain below.
- **Referenced** includes citations such as the routers' links to poteto-mode playbooks. Full plans, builds and full reviews receive helper model lines in the brief. [Factory](../../lib/pstack_models.py) reads setup-pstack to validate those roles. The agent has no corresponding setup read.
- **Optional** inputs include project skills listed under Job. A separate instruction can make one mandatory. For example, a builder with a QA proof must run the project's verify doctor before attempting the journey. Review filters out known verify skills and leaves live checks to QA. Project files vary by revision and fall outside these totals.

**Measured consumption is unknown for these fixtures.** The tables exclude brief text, project files, repeated reads and helper sessions. For a real run, match the revision using [job_exposure.skills_lock_sha](../../lib/exposure.py). Compare the absolute paths in `job_exposure.skill_paths` with [job_telemetry.skill_reads](../../lib/telemetry.py) after stripping the deployed path through `skills/`. Telemetry records distinct pinned paths from observed tool events. A partial read can register a path. A missing record means unknown, and an empty list means no reads observed. Neither path counts nor file sizes measure tokens consumed.

## Instructions delivered in the brief

- **Merge-only and rebase** cite the builder router for context. The Method section supplies the entire procedure and requires no adapter.
- **QA** uses [the lane renderer](../../lib/brief/qa.py) for head, regression and base-check on Claude Cloud, Cursor Cloud and local Docker. It embeds boot, health, driving, evidence and upload instructions. The factory-qa file is a pointer. With a configured project verify skill, the lane looks up its `SKILL.md` in the clone for doctor and driving steps. Without a usable skill the brief supplies Playwright and control-ui fallbacks.
- **Verification upkeep** starts with the [orchestrator prompt](../../lib/orchestrator_runner.py) on the configured wake harness. The router's `verify-upkeep` row directs it to `orch qa upkeep-show`. The [pass brief](../../lib/followups.py) checks for a saved result or existing correction PR first. A fresh pass names `maintain-verification-skill` for source and live checks within the resolved project skill directory. The table counts its pinned source once even though it is outside the worker install list. This is a requirement by name, with no evidence that the harness resolved it. See [upkeep scope](qa.md#verification-upkeep-cadence-and-scope).
- **Remote completion** adds [finish instructions](../../lib/brief/rules.py) to the same role list. The harness ends with `ORCH-HANDOFF: <comment-id>` or `ORCH-HANDOFF: failed`. The [waiter](../../lib/waiter.py) handles completion on the box. A sandboxed box run can also use the marker.

## Comparing revisions

Run `env -u ORCH_DB python -m tests.test_skill_inventory` at each revision and diff the output. The fixture renders [real job cases](../../tests/regenerate_brief_snapshots.py) and checks each listed file against its full SHA-256. A missing file or lock entry fails by path. For an intentional change, review the ordered paths, reasons, digest prefixes and byte totals, then replace the section below with the new output. Run `env -u ORCH_DB python -m pytest -q tests/test_skill_inventory.py` to check the snapshot and embedded instructions.

## Pinned inventory

pstack commit `c742dd61706fbacc1b95f1a20b7b988cf096ce6c`.

The installer makes these skills available in each worker harness directory.

`deslop`, `factory-builder`, `factory-qa`, `factory-reviewer`, `feed-ticket`, `headless-engineering`, `headless-plan`, `headless-review`, `init-project`, `journey-verifier`, `orchestrator`, `poteto-mode`, `principle-prove-it-works`, `tdd`, `verify-factory`.

| Key | File under the deployed checkout | Bytes | SHA-256 prefix | Purpose |
| --- | --- | ---: | --- | --- |
| builder | `skills/factory/factory-builder/SKILL.md` | 7127 | `d48ae837c74a` | Select the builder playbook and handoff steps. |
| engineering | `skills/factory/headless-engineering/SKILL.md` | 3190 | `4319d25fcb27` | Apply the ticket type and delegation rules. |
| plan | `skills/factory/headless-plan/SKILL.md` | 1962 | `4c282bfd2c3f` | Check the design against source and map criteria to proof. |
| tdd | `skills/pstack/skills/tdd/SKILL.md` | 3143 | `eeb868e2dfeb` | Start with a failing test when a cheap reproduction exists. |
| proof | `skills/pstack/skills/principle-prove-it-works/SKILL.md` | 1371 | `ec79a15025ba` | Verify the result on the real artifact. |
| comments | `skills/pstack/agents/comment-sicko.md` | 2230 | `3e239e40b7b4` | Check new comments and docstrings before ready. |
| reviewer | `skills/factory/factory-reviewer/SKILL.md` | 6986 | `3a72d3ce61dc` | Apply the review mode and issue the verdict. |
| audit | `skills/factory/headless-review/SKILL.md` | 2500 | `d2dc95bedf18` | Check affected callers and run the adversarial review. |
| claude | `skills/pstack/docs/harness/claude-code.md` | 5678 | `c79e2283d3a8` | Map tools and helper fields to Claude Code. |
| codex | `skills/factory/harness/codex.md` | 5196 | `7990a6deb215` | Map tools and helper fields to Codex. |
| cursor | `skills/factory/harness/cursor.md` | 5013 | `6182e4578639` | Apply the headless Cursor tool rules. |
| gemini | `skills/factory/harness/gemini.md` | 5219 | `ef5b8bdd7f11` | Map tools and fix rounds to Antigravity. |
| orchestrator | `skills/factory/orchestrator/SKILL.md` | 18499 | `9fe7d3b50da7` | Route the wake and resume the maintenance pass. |
| maintenance | `skills/pstack/skills/maintain-verification-skill/SKILL.md` | 4922 | `515c0eaa054b` | Check the feature map against source and live behavior. |
| QA reference | `skills/factory/factory-qa/SKILL.md` | 842 | `e5b632ada210` | Points to the lane renderer. No lane read required. |

### Required bytes by worker harness

Each nonempty row ends with the adapter named by its column. The totals include that adapter.

| Stage | Before the adapter, in order | claude | codex | cursor | gemini |
| --- | --- | ---: | ---: | ---: | ---: |
| plan full | builder, engineering, plan | 17957 | 17475 | 17292 | 17498 |
| plan light | builder | 12805 | 12323 | 12140 | 12346 |
| build | builder, engineering, tdd, proof, comments | 22739 | 22257 | 22074 | 22280 |
| fix | builder, tdd, proof | 17319 | 16837 | 16654 | 16860 |
| CI fix | builder, tdd, proof | 17319 | 16837 | 16654 | 16860 |
| review full | reviewer, proof, audit | 16535 | 16053 | 15870 | 16076 |
| review light | reviewer, proof | 14035 | 13553 | 13370 | 13576 |
| review fix-check | reviewer, proof | 14035 | 13553 | 13370 | 13576 |
| review update-check | reviewer, proof | 14035 | 13553 | 13370 | 13576 |
| review evidence-check | reviewer | 12664 | 12182 | 11999 | 12205 |
| merge-only | none | 0 | 0 | 0 | 0 |
| rebase | none | 0 | 0 | 0 | 0 |

### Required bytes outside the worker list

| Stage | Required pins | Bytes |
| --- | --- | ---: |
| QA lane | none | 0 |
| Upkeep wake | orchestrator | 18499 |
| Upkeep including a fresh pass | orchestrator, maintenance | 23421 |
| Remote completion alone | none | 0 |
