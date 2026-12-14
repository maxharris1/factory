# Implementation queue

The dispatch unit is a single ticket. The following levels show earliest possible dependency depth. They are not release gates. An exclusion only prevents simultaneous execution. The actual queue also respects host limits and in-flight work.

110 tickets across 12 areas, 168 direct prerequisites and 35 temporary exclusions. A clean queue exposes 26 roots with 25 disjoint starts.

## Areas

| Area | Tickets | Independent roots |
| --- | ---: | ---: |
| P00 Ticket fidelity | 13 | 2 |
| P01 Agent prompts and skills | 18 | 13 |
| P02 Benchmarking | 8 | 2 |
| P03 Handoffs | 9 | 1 |
| P04 QA attribution | 4 | 1 |
| P05 Developer environment parity | 8 | 1 |
| P06 Exploratory and visual QA | 8 | 2 |
| P07 Project knowledge | 9 | 0 |
| P08 Recovery | 5 | 1 |
| P09 Initiatives | 6 | 1 |
| P10 Experiments | 6 | 1 |
| P11 Project lifecycle | 16 | 1 |

## Scheduling

Conflict pairs appear once. Factory checks them in both directions. A producer that is not complete holds its dependent. Completion of each real prerequisite releases that ticket independently. Scheduling examples assume unlimited available slots, no competing backlog and successful checks.

### P00 Ticket fidelity

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P00-07A | Reproduce silent losses in a valid split | — | — | 1 |
| P00-07B | Preview the actual intake result before filing | — | — | 1 |
| P00-07C | Expose read-only ticket preflight in orch | P00-07B | — | 2 |
| P00-08A | Carry approved design references through automatic splits | P00-07A | P01-10, P01-16 | 2 |
| P00-08B | Keep a planner's assigned scope in the child issue | P00-07A | P01-10, P01-16, P00-08A | 2 |
| P00-08C | Restore scoped goals, exclusions and write paths to split tickets | P00-08B | P01-10, P01-16, P00-08A, P00-09A | 3 |
| P00-09A | Catch dropped live QA obligations before the first child is filed | P00-07A | P00-08A | 2 |
| P00-09B | Check aggregate requirement coverage across children | P00-08C, P09-01 | — | 4 |
| P00-09C | Use requirement coverage in the existing split correction path | P00-09A, P00-09B | P01-02, P00-08A | 5 |
| P00-10A | Flag unreachable and ambiguously owned proof before build | P00-07B | — | 2 |
| P00-10B | Return an unrepairable brief defect to its owner | P00-10A, P01-05 | — | 3 |
| P00-11 | Separate expected writes from read-only ticket anchors | P00-07B | — | 2 |
| P00-12 | Preview the handoffs a draft actually generates | P00-07C, P00-10A | — | 3 |

### P01 Agent prompts and skills

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P01-00 | Map pstack and Factory reads by stage and harness | — | — | 1 |
| P01-01 | Give the shared job rules one concise authoritative statement | — | — | 1 |
| P01-02 | Make planners resolve uncertainty and preserve slice obligations | — | — | 1 |
| P01-03 | Require a builder to demonstrate the outcome economically | — | — | 1 |
| P01-04 | Focus fix jobs on the failing observation and regression | — | — | 1 |
| P01-05 | Make reviews distinguish defects from unrepairable brief errors | — | — | 1 |
| P01-06 | Give live QA an evidence-first procedure for fixed scenarios | — | — | 1 |
| P01-07 | Preserve behavior when reconciling conflicting revisions | — | — | 1 |
| P01-08 | Keep merge-only work tied to the approved revision | — | — | 1 |
| P01-09 | Give the driver one actionable decision at a stop | — | — | 1 |
| P01-10 | Make upkeep verify the accuracy of journeys without expanding scope | — | — | 1 |
| P01-11 | Specialize planning and engineering skill reads by task | P01-00 | — | 2 |
| P01-12 | Keep independent review rigorous and targeted | P01-00 | P01-11 | 2 |
| P01-13 | Make intake and triage use the approved outcome consistently | P01-00 | P01-11, P01-12 | 2 |
| P01-14 | Tailor harness instructions to capabilities already available | P01-00 | P01-11 | 2 |
| P01-15 | Reduce stale and duplicated project guidance in role prompts | — | — | 1 |
| P01-16 | Make a triage follow-up actionable on its own | — | P01-10 | 1 |
| P01-17 | Verify revised initialization against the role and harness matrix | P01-01, P01-02, P01-03, P01-04, P01-05, P01-06, P01-07, P01-08, P01-09, P01-10, P01-11, P01-12, P01-13, P01-14, P01-15, P01-16 | — | 3 |

### P02 Benchmarking

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P02-01 | Freeze a reproducible benchmark cohort | — | — | 1 |
| P02-02 | Measure context size and duplication by role | — | — | 1 |
| P02-03 | Report work per verified outcome including abandoned attempts | P02-01 | — | 2 |
| P02-04 | Separate escaped defects, review noise and operator overhead | P02-01 | — | 2 |
| P02-05 | Expose a versioned release scorecard in the existing report | P02-03, P02-04, P02-08 | — | 3 |
| P02-06 | Expose scorecard data to Mission Control | P02-05 | — | 4 |
| P02-07 | Show measured outcomes alongside weekly throughput | P02-06 | — | 5 |
| P02-08 | Capture reproducible prompt cost inputs at job creation | P02-02 | — | 2 |

### P03 Handoffs

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P03-01 | Freeze approved ticket intent as a versioned record | — | — | 1 |
| P03-02 | Record scoped ticket discoveries and attempted fixes | P03-01, P11-01 | — | 2 |
| P03-03 | Define a common verifiable evidence receipt | P03-01 | — | 2 |
| P03-04 | Build role-specific context from canonical facts | P03-02, P03-03 | — | 3 |
| P03-05 | Render each accepted claim once in the job brief | P03-04 | — | 4 |
| P03-06 | Validate handoff deltas and receipts without replaying transcripts | P03-03 | — | 3 |
| P03-07 | Ingest accepted handoff deltas once | P03-02, P03-06 | — | 4 |
| P03-08 | Keep GitHub handoffs useful to people without repeating the packet | P03-05, P03-07 | P01-03, P01-04, P01-05 | 5 |
| P03-09 | Replay intent across harness changes and a fix round | P01-14, P03-08 | — | 6 |

### P04 QA attribution

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P04-01 | Distinguish product failures from an unusable QA lane | — | — | 1 |
| P04-02 | Require comparable evidence for base versus head attribution | P03-03, P04-01 | — | 3 |
| P04-03 | Attach the next actionable QA diagnosis to the existing handoff | P04-02 | P06-04 | 4 |
| P04-04 | Calibrate QA classifications against independent rulings | P02-01, P04-02 | — | 4 |

### P05 Developer environment parity

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P05-01 | Define what each QA environment can actually exercise | — | — | 1 |
| P05-02 | Extend smoke checks with a reproducible application readiness report | P05-01 | — | 2 |
| P05-03 | Offer lane-local database inspection, snapshot and reset | P05-01 | — | 2 |
| P05-04 | Capture browser diagnostics a developer would inspect | P05-01 | — | 2 |
| P05-05 | Prove developer-equivalent tooling on the disposable local lane | P05-03, P05-04 | — | 3 |
| P05-06 | Expose measured app and evidence capabilities on Claude cloud | P05-03, P05-04 | — | 3 |
| P05-07 | Expose measured app and evidence capabilities on Cursor cloud | P05-03, P05-04 | — | 3 |
| P05-08 | Give each lane a verified environment manifest | P05-02, P05-05, P05-06, P05-07 | — | 4 |

### P06 Exploratory and visual QA

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P06-01 | Derive bounded exploratory charters from approved intent | — | — | 1 |
| P06-02 | Run bounded exploration alongside fixed proof on an opt-in lane | P04-03, P05-08, P06-01 | — | 5 |
| P06-03 | Resolve versioned visual targets for each state | — | — | 1 |
| P06-04 | Deliver the relevant visual target to the assigned lane | P00-08A, P06-03 | P01-06 | 3 |
| P06-05 | Substantiate visual claims with geometry and comparison receipts | P03-03, P05-04, P06-04 | — | 4 |
| P06-06 | Expose reproducible QA evidence for and against a change | P06-02, P06-05 | — | 6 |
| P06-07 | Make QA comparisons inspectable in the existing proof panel | P06-06 | — | 7 |
| P06-08 | Demonstrate independent QA catches a plausible wrong implementation | P04-04, P06-07 | — | 8 |

### P07 Project knowledge

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P07-01 | Define scoped claims with authority and expiry | P11-01 | — | 2 |
| P07-02 | Persist project memory with reversible migrations | P07-01 | — | 3 |
| P07-03 | Index approved project guidance from trusted Git revisions | P07-01, P11-02 | — | 3 |
| P07-04 | Retrieve a bounded set of relevant project facts | P07-02, P07-03 | — | 4 |
| P07-05 | Propose durable lessons from verified ticket history | P03-07, P07-04 | — | 5 |
| P07-06 | Inject relevant knowledge with source and omission accounting | P03-04, P07-04 | — | 5 |
| P07-07 | Let operators inspect and correct Factory's beliefs | P07-05 | P00-07C, P09-06 | 6 |
| P07-08 | Explain project memory use in read-only snapshots | P07-06, P07-07 | — | 7 |
| P07-09 | Show the provenance of a job's project context | P07-08 | — | 8 |

### P08 Recovery

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P08-01 | Classify repeated attempts by evidence and actionability | — | — | 1 |
| P08-02 | Give retries a concise history and next experiment | P03-07, P08-01 | — | 5 |
| P08-03 | Recommend recovery appropriate to the QA failure | P04-03, P08-01 | — | 5 |
| P08-04 | Escalate only the unresolved decision with supporting evidence | P01-09, P08-02, P08-03 | — | 6 |
| P08-05 | Account for useful retries and avoidable human interventions | P02-04, P08-01 | — | 3 |

### P09 Initiatives

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P09-01 | Define approved initiative requirements and slice ownership | — | — | 1 |
| P09-02 | Compute the widest safe ready set for a ticket portfolio | P09-01 | — | 2 |
| P09-03 | Stage validated ticket graphs idempotently | P00-07C, P09-02 | — | 3 |
| P09-04 | Roll up evidence against the original product specification | P03-03, P09-02 | — | 3 |
| P09-05 | Check the integrated product against its approved outcome | P00-09C, P06-05, P09-04 | — | 6 |
| P09-06 | Expose initiative planning, publication and evidence status | P09-03, P09-04 | — | 4 |

### P10 Experiments

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P10-01 | Define a reversible experiment before comparing prompts | — | — | 1 |
| P10-02 | Replay treatment and baseline against the same frozen work | P02-01, P02-02, P10-01 | — | 2 |
| P10-03 | Compare observed outcome changes with uncertainty and guardrails | P02-05, P10-02 | — | 4 |
| P10-04 | Record opt-in shadow comparisons off the dispatch path | P10-03 | — | 5 |
| P10-05 | Publish a reproducible experiment report for each release | P04-04, P08-05, P10-04 | P00-07C, P09-06, P07-07 | 6 |
| P10-06 | Verify end-to-end delivery against the program baseline | P00-10B, P00-11, P00-12, P01-17, P02-07, P03-09, P06-08, P07-09, P08-04, P09-05, P09-06, P10-05, P11-09C, P11-11, P11-12 | — | 11 |

### P11 Project lifecycle

| Key | Outcome | Direct prerequisites | Conflicts listed here | Depth |
| --- | --- | --- | --- | ---: |
| P11-01 | Separate stable project identity from repository names | — | — | 1 |
| P11-02 | Validate a versioned project manifest against trusted settings | P11-01 | — | 2 |
| P11-03 | Add conversational project discovery for new and existing repos | P11-02 | P01-11, P01-12, P01-13 | 3 |
| P11-04 | Build provisional knowledge from an existing repository | P11-02 | — | 3 |
| P11-05 | Report project readiness and concrete remediation | P05-01, P11-02 | — | 3 |
| P11-06A | Generate a minimal Factory-compatible repository skeleton | P11-02 | — | 3 |
| P11-06B | Adapt scaffolds to the actual type of application | P11-06A | — | 4 |
| P11-07A | Preview authorized repository and registration changes | P11-04, P11-06B | — | 5 |
| P11-07B | Apply an approved repository plan resumably | P11-07A | — | 6 |
| P11-08 | Establish a real pilot before recommending activation | P05-02, P11-05, P11-07B | — | 7 |
| P11-09A | Connect discovery to project init, adopt, plan, apply and doctor | P11-03, P11-08 | P00-07C, P09-06, P07-07, P10-05 | 8 |
| P11-09B | Seed a project's knowledge from the approved onboarding record | P07-05, P11-09A | — | 9 |
| P11-09C | Show project readiness and knowledge gaps in Mission Control | P07-08, P11-09B | P02-07 | 10 |
| P11-10 | Detect drift between registrations, trusted guidance and the tested environment | P07-03, P11-09A | — | 9 |
| P11-11 | Review reusable lessons before any cross-project sharing | P11-09B | — | 10 |
| P11-12 | Rehearse adoption and greenfield initialization end to end | P11-09B, P11-10 | — | 10 |
