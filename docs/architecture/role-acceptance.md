# Role acceptance for the P01 prompt changes

## Offline results

The [matrix](../../tests/test_initialization_matrix.py) replayed the same fixtures against `dd5fd8d0f211ae2e608f3567598a01cec872a765`, the parent of the first P01 prompt change, and the candidate checkout. Both passed the shared authority, obligation and completion checks. The candidate also passed the new role instructions described below.

Of 176 worker briefs, 136 shrank and 40 grew. Total rendered size fell from 1,455,267 to 1,440,515 UTF-8 bytes with each case counted once. All 18 QA briefs shrank. Required worker paths stayed the same, but file sizes changed. For example, a local Codex full review saved 267 brief bytes while its reviewer and audit guides grew by 796 bytes combined.

**Missing proof fails even when the brief gets shorter.** The negative control deletes the line assigning `ac-2` to QA on `start-free`. The heading, example, job data and parser still exist. The fixture checks the ordered obligations before the example, independently of byte totals.

## Parser checks and authority

- **Workers** receive the same merged project context on the box and remote PC. Ticket text cannot change the rules or completion steps. Workers cannot grant approvals or merge PRs. The fixture fills the rendered header and checks a sample body against both the original job and the metadata recovered from the brief. It checks local completion commands and parses remote success and failure markers.
- **Planning and building** preserve the new journey, named proof and estimate or per-criterion output. A second plan keeps earlier mappings. The candidate also asks for material unknowns, verbatim split criteria and the observed build delta. Review, QA and CI fixes carry regression evidence. A missing CI log calls for retrieval.
- **Review** keeps QA ownership, independent checks and the prohibition on pushing. A missing QA report calls for a blocked verdict. **Rebase** uses the expected head as the lease and stops on unresolved conflicts. **Approved merges** require the candidate to check the approved revision and the merge's first parent. Ordinary merge resolution stays within conflict hunks.
- **Unavailable inputs** were exercised. A missing adapter or deployed root yields only questions. Missing project context points back to the base. A QA lane without a project driver gets fallback instructions.
- **QA** keeps the assigned scenarios, pass tests and evidence requirements. The fixture fills the result template and calls the lane validator against the intended head or base. It also parses the aggregate QA comment for the head. The lane cannot edit or post a Factory handoff.
- **Driver, intake and upkeep** exercise the wait reply parser, wake finish and upkeep command parsers, ticket examples and a generated follow-up. The fixture intercepts writes after argument parsing. It checks that the candidate respects prior rulings, preserves follow-up evidence and keeps upkeep within the verification directory.

## Skipped runs and empirical outcomes

No offline matrix case was skipped. No live runs were attempted on Claude, Codex, Cursor, Gemini, Grok, Claude Cloud, Cursor Cloud or local Docker. Gemini has an adapter and remains refused in this checkout's `orch.yml`. The wake prompt is shared across orchestrator harnesses. No driver model endpoint, remote device, live application or dispatcher was exercised.

Actual reads, billed tokens, latency, cost, approval rates and user outcomes remain unknown. These fixtures give each variant equal weight. See the [evaluation protocol](../initiatives/factory-intelligence/evaluation.md) for live comparisons.

## Replay

Run from the repository root with the locked dependencies. The first command needs the predecessor Git object. It extracts that revision into a temporary directory and supplies the same test inputs to both renderers. The second command checks the candidate and negative control even in a shallow checkout.

```sh
env -u ORCH_DB python -m tests.test_initialization_matrix --check
env -u ORCH_DB python -m pytest -q tests/test_initialization_matrix.py
```

Omit `--check` to print the table rows. Review changed obligations and paths before updating the measurements.

## Measurements

Each worker cell lists **Claude · Codex · Cursor · Gemini** in that order. Each pair is **box/remote**. QA runners produced identical text for each lane, so one value covers all three. The driver count sums system and user content. The wake uses the fixed checkout path `/srv/orch/factory`. The upkeep and follow-up rows count the additional pass instructions and issue body respectively.

Brief counts exclude skill contents. Read names follow the [pinned inventory](agent-skills.md). The adapter is the one for that column. `verify-live` is a project lookup with unknown file size. A fresh upkeep pass adds maintenance to the wake read. The candidate orchestrator directs new slices to feed-ticket. Skill rows give individual file sizes after checking each digest against its revision's lock.

| Fixture | Reads or file | Predecessor bytes | Candidate bytes |
| --- | --- | --- | --- |
| plan full | builder, engineering, plan, adapter | 8709/8997 · 8679/8964 · 8695/8983 · 8692/8980 | 9709/10042 · 9689/10018 · 9704/10037 · 9701/10034 |
| plan light | builder, adapter | 8413/8687 · 8368/8641 · 8396/8670 · 8393/8667 | 9391/9710 · 9356/9673 · 9383/9702 · 9380/9699 |
| build | builder, engineering, tdd, proof, comments, adapter | 8722/9031 · 8632/8935 · 8632/8941 · 8629/8938 | 9219/9580 · 9139/9492 · 9138/9499 · 9135/9496 |
| fix | builder, tdd, proof, adapter | 7832/8127 · 7704/7995 · 7732/8027 · 7729/8024 | 8480/8820 · 8362/8697 · 8389/8729 · 8386/8726 |
| CI fix | builder, tdd, proof, adapter | 13959/14247 · 13831/14116 · 13859/14147 · 13856/14144 | 14068/14401 · 13950/14279 · 13977/14310 · 13974/14307 |
| review full | reviewer, proof, audit, adapter | 9768/10158 · 9736/10123 · 9757/10147 · 9754/10144 | 9615/10050 · 9593/10024 · 9613/10048 · 9610/10045 |
| review light | reviewer, proof, adapter | 9712/10095 · 9666/10047 · 9695/10078 · 9692/10075 | 9559/9987 · 9523/9948 · 9551/9979 · 9548/9976 |
| review fix-check | reviewer, proof, adapter | 10947/11330 · 10901/11282 · 10930/11313 · 10927/11310 | 10653/11081 · 10617/11042 · 10645/11073 · 10642/11070 |
| review update-check | reviewer, proof, adapter | 9638/10021 · 9592/9973 · 9621/10004 · 9618/10001 | 9344/9772 · 9308/9733 · 9336/9764 · 9333/9761 |
| review evidence-check | reviewer, adapter | 8630/9006 · 8584/8959 · 8613/8989 · 8610/8986 | 8413/8834 · 8377/8796 · 8405/8826 · 8402/8823 |
| merge-only | none | 6100/6367 · 6009/6276 · 6017/6284 · 6017/6284 | 5959/6271 · 5868/6179 · 5876/6188 · 5876/6188 |
| rebase | none | 6833/7100 · 6742/7009 · 6750/7017 · 6750/7017 | 6916/7228 · 6825/7136 · 6833/7145 · 6833/7145 |
| plan round 2 | builder, engineering, plan, adapter | 8344/8632 · 8314/8599 · 8330/8618 · 8327/8615 | 9088/9421 · 9068/9397 · 9083/9416 · 9080/9413 |
| QA fix | builder, tdd, proof, adapter | 7784/8079 · 7656/7947 · 7684/7979 · 7681/7976 | 8432/8772 · 8314/8649 · 8341/8681 · 8338/8678 |
| reopen | builder, tdd, proof, adapter | 8003/8298 · 7875/8166 · 7903/8198 · 7900/8195 | 8094/8434 · 7976/8311 · 8003/8343 · 8000/8340 |
| approved merge | none | 6342/6609 · 6251/6518 · 6259/6526 · 6259/6526 | 8099/8411 · 8008/8319 · 8016/8328 · 8016/8328 |
| CI log unavailable | builder, tdd, proof, adapter | 7683/7971 · 7555/7840 · 7583/7871 · 7580/7868 | 7792/8125 · 7674/8003 · 7701/8034 · 7698/8031 |
| context unavailable | builder, engineering, tdd, proof, comments, adapter | 8568/8877 · 8478/8781 · 8478/8787 · 8475/8784 | 9065/9426 · 8985/9338 · 8984/9345 · 8981/9342 |
| adapter unavailable | none | 4801/5061 · 4793/5054 · 4801/5061 · 4801/5061 | 4660/4965 · 4652/4957 · 4660/4965 · 4660/4965 |
| QA report unavailable | reviewer, adapter | 8157/8533 · 8111/8486 · 8140/8516 · 8137/8513 | 7805/8226 · 7769/8188 · 7797/8218 · 7794/8215 |
| builder root unavailable | none | 4813/5066 · 4806/5061 · 4813/5066 · 4813/5066 | 4548/4839 · 4541/4834 · 4548/4839 · 4548/4839 |
| reviewer root unavailable | none | 5629/5984 · 5621/5978 · 5629/5984 · 5629/5984 | 5214/5607 · 5206/5601 · 5214/5607 · 5214/5607 |
| QA head | verify-live | 14477 | 21763 |
| QA head-fallback | none | 13901 | 21366 |
| QA regression | verify-live | 14518 | 21810 |
| QA regression-fallback | none | 13942 | 21413 |
| QA base-check | verify-live | 14527 | 21819 |
| QA base-check-fallback | none | 13951 | 21422 |
| Driver question | none | 1938 | 3324 |
| Intake and triage wake | orchestrator | 862 | 862 |
| Fresh upkeep pass | maintenance | 1304 | 1658 |
| Triage follow-up | none | 381 | 591 |
| Skill | builder | 7127 | 7479 |
| Skill | engineering | 3454 | 3190 |
| Skill | plan | 1939 | 1962 |
| Skill | tdd | 3143 | 3143 |
| Skill | proof | 1371 | 1371 |
| Skill | comments | 2230 | 2230 |
| Skill | reviewer | 6604 | 6986 |
| Skill | audit | 2086 | 2500 |
| Skill | claude | 5678 | 5678 |
| Skill | codex | 5196 | 5196 |
| Skill | cursor | 5013 | 5013 |
| Skill | gemini | 5219 | 5219 |
| Skill | orchestrator | 18053 | 18494 |
| Skill | maintenance | 4922 | 4922 |
| Skill | feed-ticket | 16036 | 17984 |
