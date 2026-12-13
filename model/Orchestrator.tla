---- MODULE Orchestrator ----
\* Ticket loop from SPEC section 4.
\* State names are the orch:state labels (kebab-case). T1 is the kind=go handoff.
\* T9 (post-merge) is in this module. Phase 1 config sets AllowPostMerge to FALSE.

EXTENDS Integers

CONSTANTS AllowPostMerge, Omit

VARIABLES state, paused, cap, configOk, flags, counts, external, qa, ci

vars == <<state, paused, cap, configOk, flags, counts, external, qa, ci>>

States == {
  "intake", "refused", "questions", "waiting-max", "planning", "plan-check",
  "building", "review", "fixing", "stuck", "capped", "blocked", "ship",
  "merged", "handed-off", "merge-queue", "updating", "waiting-external",
  "awaiting-ok", "post-merge", "done", "abandoned", "handed-off-externally"
}

\* handed-off is not terminal (#108): the poll still watches it, for a merge
\* and for a trusted ready that re-enters review inside the cap. merge-queue
\* and updating (#130) are watched the same way, every cycle.
Terminal == {"refused", "stuck", "abandoned", "done"}

\* Every state a tracked PR can be in when the poll sees it merged (#108).
\* Intake and questions have no PR yet; merged, post-merge and done are past it.
MergeFrom == {
  "planning", "plan-check", "building", "review", "fixing", "capped", "blocked",
  "ship", "awaiting-ok", "waiting-external", "stuck", "handed-off",
  "merge-queue", "updating"
}

\* States whose job T6 times out. post-merge is not here because T9 is not
\* built: no post-merge job exists to time out. TODO(T9): when T9 is
\* scheduled, add post-merge here and PostMerge --> Stuck to section 4.1 and
\* CHART_TRANSITIONS.
JobStates == {"planning", "building", "review", "fixing"}

AfterGo == {
  "planning", "plan-check", "building", "review", "fixing", "capped", "blocked",
  "ship", "merged", "handed-off", "merge-queue", "updating", "waiting-external",
  "awaiting-ok", "post-merge", "done", "stuck", "handed-off-externally"
}

ReviewAndAfter == {
  "review", "fixing", "capped", "blocked", "ship", "merged", "handed-off",
  "merge-queue", "updating", "waiting-external", "awaiting-ok", "post-merge",
  "done"
}

\* Past ship: the head these states hold is covered (or merged by hand). In
\* ship and awaiting-ok a new head can uncover it (T4HeadMoves).
Covered == {
  "merged", "handed-off", "merge-queue", "updating", "waiting-external",
  "post-merge", "done"
}

Decided == {"T1", "T1P", "T2", "T3", "T4", "T5", "T6", "T7", "T8", "T9", "TL", "TQ", "TR", "TRB", "TST", "TU"}

\* #749. States a Linear handoff name (orch.yml linear_handoff_states) parks
\* in handed-off-externally. orch.db keeps stuck as a flag on one of the
\* others; here it is a state. In ship, handed-off, merge-queue, updating and
\* waiting-external that name is the factory's own move and changes nothing.
HandoffFrom == {
  "planning", "plan-check", "building", "review", "fixing", "capped",
  "blocked", "waiting-max", "awaiting-ok", "stuck"
}

\* Past go and not finished: the tickets Linear Done or Canceled settles.
LinearFrom == HandoffFrom \cup {
  "ship", "handed-off", "merge-queue", "updating", "waiting-external",
  "handed-off-externally"
}

Guards == {"ShipGuard", "QaGuard", "StackGuard", "HoldGuard", "StackRound", "Stall", "CiGuard", "VisualGuard"}

QaRuns == {"none", "running", "pass", "partial", "fail", "blocked", "env-failed", "not-required"}

ASSUME AllowPostMerge \in BOOLEAN
ASSUME Omit \subseteq Decided \cup Guards

QueueStates == {"merge-queue", "waiting-external"}

RebaseReturnTo == QueueStates \cup {"awaiting-ok", "capped", "handed-off"}

TypeOK ==
  /\ state \in States
  /\ paused \in {"none", "questions", "building", "fixing", "review", "qa", "repeat", "updating"}
  /\ cap \in {0, 1, 3}
  /\ configOk \in BOOLEAN
  /\ flags \in [
       covered: BOOLEAN, planOk: BOOLEAN, questionsDone: BOOLEAN, byHand: BOOLEAN,
       reopenHold: BOOLEAN, rebase: {"none", "capped", "other", "review"},
       stack: {"none", "parent", "held"}, stopOn: {"rounds", "convergence"},
       startBeforeCi: BOOLEAN, enginePending: BOOLEAN,
       left: {"none"} \cup RebaseReturnTo
     ]
  /\ external \in {"none"} \cup HandoffFrom
  /\ counts \in [
       round: 0..5,
       gate: 0..3,
       planGaps: 0..2,
       deaths: 0..2,
       declines: 0..3,
       extra: 0..1,
       updates: 0..2,
       flat: 0..2,
       revised: 0..1,
       priorFlat: 0..2,
       priorRevised: 0..1
     ]
  /\ qa \in [gate: BOOLEAN, run: QaRuns, envFails: 0..2, visual: BOOLEAN]
  /\ ci \in {"none", "pending", "green", "red", "red-counted"}

Init ==
  /\ state = "intake"
  /\ paused = "none"
  /\ cap = 0
  /\ configOk \in BOOLEAN
  /\ flags \in [
       covered: {FALSE}, planOk: {FALSE}, questionsDone: {FALSE},
       byHand: {FALSE}, reopenHold: {FALSE}, rebase: {"none"},
       stack: {"none", "parent"}, stopOn: {"rounds", "convergence"},
       startBeforeCi: BOOLEAN, enginePending: {FALSE}, left: {"none"}
     ]
  /\ counts = [
       round |-> 0, gate |-> 0,
       planGaps |-> 0, deaths |-> 0, declines |-> 0,
       extra |-> 0, updates |-> 0,
       flat |-> 0, revised |-> 0, priorFlat |-> 0, priorRevised |-> 0
     ]
  /\ external = "none"
  /\ qa \in [gate: BOOLEAN, run: {"none"}, envFails: {0}, visual: {FALSE}]
  /\ ci = "none"

QaReset == [qa EXCEPT !.run = "none", !.envFails = 0]

Conv == flags.stopOn = "convergence"

Lows == IF counts.revised = 1 THEN BOOLEAN ELSE {TRUE}

Advanced(c) == [c EXCEPT !.priorFlat = counts.flat, !.priorRevised = counts.revised]

Counted(c, low) ==
  IF Conv
  THEN [Advanced(c) EXCEPT !.revised = 1, !.flat = IF low THEN 0 ELSE IF @ < 2 THEN @ + 1 ELSE 2]
  ELSE c

Uncounted(c) ==
  IF c.round = 0 THEN [c EXCEPT !.flat = 0, !.revised = 0]
  ELSE [c EXCEPT !.flat = c.priorFlat, !.revised = c.priorRevised]

Stalls(low) == "Stall" \notin Omit /\ Conv /\ ~low /\ counts.flat >= 1

NewHeadFrom == {"building", "fixing", "ship", "awaiting-ok", "handed-off", "merge-queue", "updating"}

QaFollowsHead == qa' = IF state' = "review" /\ state \in NewHeadFrom THEN QaReset ELSE qa

ReviewedHead == {"review", "ship", "awaiting-ok"}

\* With start_before_ci, BLOCKED and capped keep the reviewed head's CI as read,
\* since a go resumes that head. Without it review starts only on green, which
\* the resume reads again.
HoldsHead(s, p) ==
  \/ s \in ReviewedHead
  \/ flags.startBeforeCi /\ s \in {"blocked", "capped"}
  \/ (s = "waiting-max" /\ p \in {"review", "qa", "repeat"})

HeadHeld == HoldsHead(IF state = "handed-off-externally" THEN external ELSE state, paused)

CiFollowsHead ==
  ci' = IF ~HoldsHead(state', paused') THEN "none" ELSE IF HeadHeld THEN ci ELSE "green"

CiFollowsHeadOrPending == CiFollowsHead \/ (flags.startBeforeCi /\ ci' = "pending")

QaCovers == ~qa.gate \/ qa.run \in {"pass", "partial", "not-required"}

\* Valid config: brief posted, questions step starts. Invalid config: refused.
IntakeBrief ==
  /\ state = "intake"
  /\ configOk
  /\ state' = "questions"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T7. Config refused. Wake Grok Bot once.
IntakeRefused ==
  /\ "T7" \notin Omit
  /\ state = "intake"
  /\ ~configOk
  /\ state' = "refused"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T5. A questions comment sets orch:state/waiting-max. Not a review round.
T5Ask ==
  /\ "T5" \notin Omit
  /\ state \in {"questions", "building", "fixing"}
  /\ state' = "waiting-max"
  /\ paused' = state
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T5. Answers re-queue the same step.
T5Answer ==
  /\ "T5" \notin Omit
  /\ state = "waiting-max"
  /\ paused \notin {"qa", "repeat"}
  /\ state' = paused
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = counts
  /\ qa' = qa
  /\ CiFollowsHead

QaParkAnswered ==
  /\ "T5" \notin Omit
  /\ state = "waiting-max"
  /\ paused = "qa"
  /\ state' = "review"
  /\ paused' = "none"
  /\ qa' = QaReset
  /\ UNCHANGED <<cap, configOk, flags, counts, external, ci>>

T5Abandon ==
  /\ "T5" \notin Omit
  /\ state = "waiting-max"
  /\ state' = "abandoned"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.reopenHold = FALSE, !.rebase = "none", !.enginePending = FALSE,
       !.left = "none"]
  /\ counts' = [counts EXCEPT !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T1. kind=go handoff (orch:go) after Questions. Over 3 files: queue plan.
T1KindGoPlan ==
  /\ "T1" \notin Omit
  /\ state = "questions"
  /\ state' = "planning"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.questionsDone = TRUE]
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T1. kind=go handoff. 3 files or fewer: queue build.
T1KindGoBuild ==
  /\ "T1" \notin Omit
  /\ state = "questions"
  /\ state' = "building"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.questionsDone = TRUE]
  /\ counts' = [counts EXCEPT !.deaths = 0, !.gate = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T1PPlanPosted ==
  /\ "T1P" \notin Omit
  /\ state = "planning"
  /\ state' = "plan-check"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T1PPlanGapOnce ==
  /\ "T1P" \notin Omit
  /\ state = "plan-check"
  /\ counts.planGaps = 0
  /\ state' = "planning"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.planGaps = 1, !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T1PPlanGapStuck ==
  /\ "T1P" \notin Omit
  /\ state = "plan-check"
  /\ counts.planGaps = 1
  /\ state' = "stuck"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.planGaps = 2, !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T1PPlanMapped ==
  /\ "T1P" \notin Omit
  /\ state = "plan-check"
  /\ state' = "building"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.planOk = TRUE]
  /\ counts' = [counts EXCEPT !.deaths = 0, !.gate = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #502. A mapped plan over factory.md's plan.max_lines or plan.max_criteria
\* waits for Max with the build paused; answers or an approver's go resume it.
T1PPlanOverSize ==
  /\ "T1P" \notin Omit
  /\ state = "plan-check"
  /\ state' = "waiting-max"
  /\ paused' = "building"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.planOk = TRUE]
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #1117. On a GitHub-ticket repo with an intake label, an over-size plan
\* whose split parses into 2+ parts is filed as tickets and this one abandoned.
T1PPlanAutoSplit ==
  /\ "T1P" \notin Omit
  /\ state = "plan-check"
  /\ state' = "abandoned"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.planOk = TRUE]
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

Unheld == flags.stack # "held" \/ "HoldGuard" \in Omit

keep ==
  cap' = cap /\ configOk' = configOk /\ paused' = "none" /\ external' = external

\* T2. ready head=<sha>, then CI on that SHA.
T2ReadyGreen ==
  /\ "T2" \notin Omit
  /\ state \in {"building", "fixing"}
  /\ flags.rebase = "none"
  /\ state' = "review"
  /\ paused' = "none"
  /\ external' = external
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.covered = FALSE]
  /\ counts' = [counts EXCEPT !.gate = 0, !.deaths = 0]
  /\ \/ /\ cap = 0
        /\ cap' \in {1, 3}
     \/ /\ cap \in {1, 3}
        /\ cap' = cap
  /\ QaFollowsHead
  /\ CiFollowsHead

T2ReadyPending ==
  /\ "T2" \notin Omit
  /\ flags.startBeforeCi
  /\ state \in {"building", "fixing"}
  /\ flags.rebase = "none"
  /\ state' = "review"
  /\ paused' = "none"
  /\ external' = external
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.covered = FALSE]
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ \/ /\ cap = 0
        /\ cap' \in {1, 3}
     \/ /\ cap \in {1, 3}
        /\ cap' = cap
  /\ QaFollowsHead
  /\ ci' = "pending"

GreenResetsGateOrPending(c) ==
  \/ /\ counts' = [c EXCEPT !.gate = 0]
     /\ CiFollowsHead
  \/ /\ flags.startBeforeCi
     /\ counts' = c
     /\ ci' = "pending"

CiSettles ==
  /\ state = "review"
  /\ ci = "pending"
  /\ ci' \in {"green", "red"}
  /\ UNCHANGED <<state, paused, cap, configOk, flags, counts, external, qa>>

ReviseReadsCi == ci # "pending" /\ (ci = "red" => counts.gate < 2)

ReviseGate(c) ==
  IF ci = "red" THEN [c EXCEPT !.gate = @ + 1]
  ELSE IF ci = "green" /\ flags.startBeforeCi THEN [c EXCEPT !.gate = 0]
  ELSE c

\* The gate counts a red head once (ci_events). A REVISE that caps on red keeps
\* the head, so an overrule's next verdict reads it as already counted.
ReviseCiFollowsHead ==
  IF ci = "red" /\ state' = "capped" THEN ci' = "red-counted" ELSE CiFollowsHead

PastCap == counts.round > cap + counts.extra

AtCap == counts.round + 1 >= cap + counts.extra

\* #2125. A TLC bound: past the cap, a rebase re-reviews the stopped round.
RebaseRound ==
  IF (flags.rebase = "capped" \/ PastCap) /\ counts.round > 0
  THEN counts.round - 1 ELSE counts.round

RebaseCounts(c) == IF RebaseRound < counts.round THEN Uncounted(c) ELSE c

T2CiRed ==
  /\ "T2" \notin Omit
  /\ state \in {"building", "fixing"}
  /\ counts.gate < 2
  /\ state' = state
  /\ keep
  /\ flags' = [flags EXCEPT !.rebase = "none", !.left = "none"]
  /\ counts' = RebaseCounts([counts EXCEPT !.gate = @ + 1, !.deaths = 0, !.round = RebaseRound])
  /\ QaFollowsHead
  /\ CiFollowsHead

T2CiRedStuck ==
  /\ "T2" \notin Omit
  /\ state \in {"building", "fixing"}
  /\ counts.gate = 2
  /\ state' = "stuck"
  /\ keep
  /\ flags' = [flags EXCEPT !.rebase = "none", !.left = "none"]
  /\ counts' = [counts EXCEPT !.gate = 3, !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T2ReadyCovered ==
  /\ "T2" \notin Omit
  /\ state = "fixing"
  /\ flags.covered
  /\ QaCovers
  /\ state' = "ship"
  /\ keep
  /\ flags' = [flags EXCEPT !.reopenHold = FALSE]
  /\ counts' = [counts EXCEPT !.gate = 0, !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T6. No handoff, or the job timeout. Retry once. Second time: stuck.
\* Section 4.1 draws that edge from Planning, Review, and Fixing, and from Building.
\* Issue #75: a dead job (its runner and worker confirmed gone) is a job
\* death here, the same as a timeout. A job its bot claimed and never started
\* is put back in the queue as the same job: the ticket's state, round and
\* deaths do not change, so that requeue is a stutter step and has no action.
T6JobRetry ==
  /\ "T6" \notin Omit
  /\ state \in JobStates
  /\ counts.deaths = 0
  /\ state' = state
  /\ paused' = paused
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.deaths = 1]
  /\ QaFollowsHead
  /\ CiFollowsHead

T6JobStuck ==
  /\ "T6" \notin Omit
  /\ state \in JobStates
  /\ counts.deaths = 1
  /\ state' = "stuck"
  /\ keep
  /\ flags' = [flags EXCEPT !.rebase = "none", !.left = "none"]
  /\ counts' = [counts EXCEPT !.deaths = 2]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T3. REVISE under the effective cap (cap plus Max's extra rounds) queues fix.
\* A REVISE also replaces a held APPROVE (T4H, issue #86).
T3Revise ==
  /\ "T3" \notin Omit
  /\ ReviseReadsCi
  /\ state \in {"review", "awaiting-ok"}
  /\ keep
  /\ \E low \in Lows :
       /\ ~Stalls(low)
       /\ \/ /\ ~AtCap
             /\ state' = "fixing"
             /\ flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "none", !.enginePending = FALSE]
             /\ counts' = ReviseGate(Counted([counts EXCEPT !.round = @ + 1, !.deaths = 0], low))
          \/ /\ AtCap
             /\ ~Conv \/ flags.rebase = "review"
             /\ state' = "capped"
             /\ \E ep \in (IF flags.rebase = "review" THEN {FALSE} ELSE BOOLEAN) :
                  flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "none", !.enginePending = ep]
             /\ counts' = ReviseGate(Counted([counts EXCEPT !.round = cap + counts.extra, !.deaths = 0], low))
  /\ QaFollowsHead
  /\ ReviseCiFollowsHead

\* #2150. Past the cap, the round saturates for TLC, as in T3Repeat.
T3Continue ==
  /\ "T3" \notin Omit
  /\ ReviseReadsCi
  /\ state \in {"review", "awaiting-ok"}
  /\ Conv /\ AtCap /\ flags.rebase # "review"
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "none"]
  /\ \E low \in Lows :
       /\ ~Stalls(low)
       /\ counts' = ReviseGate(Counted([counts EXCEPT !.deaths = 0, !.extra = 1,
            !.round = IF PastCap THEN @ ELSE @ + 1], low))
  /\ QaFollowsHead
  /\ CiFollowsHead

T3Stalled ==
  /\ "T3" \notin Omit
  /\ ReviseReadsCi
  /\ state \in {"review", "awaiting-ok"}
  /\ Conv /\ counts.flat >= 1
  /\ state' = "capped"
  /\ keep
  /\ \E ep \in BOOLEAN :
       flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "none", !.enginePending = ep]
  /\ counts' = ReviseGate(Counted([counts EXCEPT !.deaths = 0,
       !.round = IF PastCap THEN @ ELSE @ + 1], FALSE))
  /\ QaFollowsHead
  /\ ReviseCiFollowsHead

\* #2125. A REVISE that blocks again on an earlier round's finding. Past the
\* cap, the round saturates for TLC, as extra does.
T3Repeat ==
  /\ "T3" \notin Omit
  /\ state \in {"review", "awaiting-ok"}
  /\ ~Conv \/ counts.revised = 1
  /\ state' = "waiting-max"
  /\ paused' = "repeat"
  /\ external' = external /\ cap' = cap /\ configOk' = configOk
  /\ \E ep \in BOOLEAN :
       flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "none", !.enginePending = ep]
  /\ counts' = Counted([counts EXCEPT !.deaths = 0,
       !.round = IF PastCap THEN @ ELSE @ + 1], FALSE)
  /\ QaFollowsHead
  /\ CiFollowsHead

T3ReviseCiRedStuck ==
  /\ "T3" \notin Omit
  /\ state \in {"review", "awaiting-ok"}
  /\ flags.startBeforeCi /\ ci = "red" /\ counts.gate = 2
  /\ state' = "stuck"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "none"]
  /\ counts' = [counts EXCEPT !.gate = 3, !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T3Unsat ==
  /\ "T3" \notin Omit
  /\ state \in {"review", "awaiting-ok"}
  /\ state' = "waiting-max"
  /\ paused' = "review"
  /\ external' = external
  /\ cap' = cap
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "none"]
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T7. BLOCKED, checked like REVISE. No known answer. Wake Grok Bot once.
T7Blocked ==
  /\ "T7" \notin Omit
  /\ state = "review"
  /\ state' = "blocked"
  /\ keep
  /\ flags' = [flags EXCEPT !.rebase = "none"]
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T4. APPROVE ac=met head=<sha> on the current head. A later patch diff sends it back.
T4Approve ==
  /\ "T4" \notin Omit
  /\ state = "review"
  /\ ci = "green" \/ "CiGuard" \in Omit
  /\ QaCovers \/ "QaGuard" \in Omit
  /\ state' = "ship"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = TRUE, !.reopenHold = FALSE, !.rebase = "none"]
  /\ counts' = [counts EXCEPT !.deaths = 0, !.gate = IF flags.startBeforeCi THEN 0 ELSE @]
  /\ QaFollowsHead
  /\ CiFollowsHead

T4ApproveQaFail ==
  /\ "T4" \notin Omit
  /\ state = "review"
  /\ ci = "green"
  /\ qa.gate
  /\ qa.run = "fail"
  /\ T3Revise \/ T3Continue \/ T3Stalled

T4ApproveCiRed ==
  /\ "T4" \notin Omit
  /\ state = "review"
  /\ ~flags.startBeforeCi \/ ci \in {"red", "red-counted"}
  /\ counts.gate < 2 \/ ci = "red-counted"
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = TRUE, !.rebase = "none"]
  /\ counts' = [counts EXCEPT !.gate = IF ci = "red-counted" THEN @ ELSE @ + 1, !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T4ApproveCiRedStuck ==
  /\ "T4" \notin Omit
  /\ state = "review"
  /\ flags.startBeforeCi /\ ci = "red" /\ counts.gate = 2
  /\ state' = "stuck"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = TRUE, !.rebase = "none"]
  /\ counts' = [counts EXCEPT !.gate = 3, !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T4PatchDiffers ==
  /\ "T4" \notin Omit
  /\ state = "ship"
  /\ Unheld
  /\ state' = "review"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE]
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHeadOrPending

T4ShipMerge ==
  /\ "T4" \notin Omit
  /\ state = "ship"
  /\ flags.covered \/ "ShipGuard" \in Omit
  /\ flags.stack = "none" \/ "StackGuard" \in Omit
  /\ ~qa.visual \/ "VisualGuard" \in Omit
  /\ state' = "merged"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T4ShipHandoff ==
  /\ "T4" \notin Omit
  /\ state = "ship"
  /\ flags.covered
  /\ flags.stack = "none"
  /\ ~qa.visual
  /\ state' = "handed-off"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #130. finish_line merge (ship = handoff or merge): the PR is marked ready
\* and waits in the merge queue instead of handed-off, watched until it merges.
T4ShipQueue ==
  /\ "T4" \notin Omit
  /\ state = "ship"
  /\ flags.covered
  /\ flags.stack = "none"
  /\ ~qa.visual
  /\ state' = "merge-queue"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T4ShipAfter ==
  /\ "T4" \notin Omit
  /\ state = "ship"
  /\ flags.covered
  /\ flags.stack = "none"
  /\ state' = "waiting-external"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* A new head is pushed while the ticket ships or waits for the approver's OK.
\* The APPROVE no longer covers the PR head.
T4HeadMoves ==
  /\ "T4" \notin Omit
  /\ state \in {"ship", "awaiting-ok"}
  /\ flags.covered
  /\ state' = state
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE]
  /\ counts' = counts
  /\ qa' = QaReset
  /\ CiFollowsHead

\* T4H (issues #86, #183). ship = merge or handoff and the PR is held (hold
\* label, hold.paths, or a QA PASS with visual evidence): no ship until the
\* approver's OK at the covered head, or the approver removes a label-only
\* hold. A visual hold is never label-only. The OK then ships as T4 would:
\* merged, merge-queue (finish_line merge) or handed-off. A head whose patch
\* differs goes back to review.
T4Hold ==
  /\ "T4" \notin Omit
  /\ state = "ship"
  /\ flags.covered
  /\ flags.stack = "none"
  /\ state' = "awaiting-ok"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T4HoldOk ==
  /\ "T4" \notin Omit
  /\ state = "awaiting-ok"
  /\ flags.covered
  /\ state' = "merged"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T4HoldUnlabel ==
  /\ "T4" \notin Omit
  /\ state = "awaiting-ok"
  /\ flags.covered
  /\ ~qa.visual
  /\ state' = "merged"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T4HoldOkQueue ==
  /\ "T4" \notin Omit
  /\ state = "awaiting-ok"
  /\ flags.covered
  /\ state' = "merge-queue"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T4HoldOkHandoff ==
  /\ "T4" \notin Omit
  /\ state = "awaiting-ok"
  /\ flags.covered
  /\ state' = "handed-off"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T4HoldPatchDiffers ==
  /\ "T4" \notin Omit
  /\ state = "awaiting-ok"
  /\ state' = "review"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE]
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHeadOrPending

T4HoldBaseUpdate ==
  /\ "T4" \notin Omit
  /\ state = "awaiting-ok"
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE]
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T8. ok head=<sha> on the previewed SHA ships. Decline fixes, also while
\* an update is queued. The third decline marks the ticket stuck.
T8Waiting ==
  \/ state = "waiting-external"
  \/ "TU" \notin Omit /\ state = "updating" /\ flags.left = "waiting-external"

T8Ok ==
  /\ "T8" \notin Omit
  /\ state = "waiting-external"
  /\ state' = "merged"
  /\ keep
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T8Decline ==
  /\ "T8" \notin Omit
  /\ T8Waiting
  /\ counts.declines < 2
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.left = "none"]
  /\ counts' = [counts EXCEPT !.declines = @ + 1, !.deaths = 0, !.gate = 0, !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T8DeclineStuck ==
  /\ "T8" \notin Omit
  /\ T8Waiting
  /\ counts.declines = 2
  /\ state' = "stuck"
  /\ keep
  /\ flags' = [flags EXCEPT !.left = "none"]
  /\ counts' = [counts EXCEPT !.declines = 3, !.deaths = 0, !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* T9. Present in the model. Enabled only when the project has post_merge.
\* Phase 1 config sets AllowPostMerge to FALSE, so this action is never enabled there.
T9PostMerge ==
  /\ "T9" \notin Omit
  /\ AllowPostMerge
  /\ state = "merged"
  /\ state' = "post-merge"
  /\ keep
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.deaths = 0, !.gate = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

MergedDone ==
  /\ state = "merged"
  /\ state' = "done"
  /\ keep
  /\ flags' = flags
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

T9Pass ==
  /\ "T9" \notin Omit
  /\ state = "post-merge"
  /\ state' = "done"
  /\ keep
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

T9Fail ==
  /\ "T9" \notin Omit
  /\ state = "post-merge"
  /\ state' = "done"
  /\ keep
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* Max's extra round is recorded on the ticket (cap_extra, issue #105) and
\* raises the effective cap by one. Bounded at 1 for TLC: a later OK keeps it.
MaxOkAnotherRound ==
  /\ state = "capped"
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.enginePending = FALSE]
  /\ counts' = [counts EXCEPT !.deaths = 0, !.extra = 1]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #891. Max can hand a ticket off before its first review, when the model
\* has drawn no cap yet. orch.db always has the risk cap, so leaving
\* handed-off draws it here as T2ReadyGreen does.
HandoffCaps == IF cap = 0 THEN {1, 3} ELSE {cap}

\* #118. An approver's go on a handed-off ticket whose next round would pass
\* the effective cap is the same extra round, and the approved round counts as
\* completed. Bounded at 1 for TLC: a go at the cap after a second handoff is
\* not modeled.
MaxOkAfterHandoff ==
  /\ state = "handed-off"
  /\ cap' \in HandoffCaps
  /\ counts.round + 1 >= cap' + counts.extra
  /\ counts.extra = 0
  /\ state' = "fixing"
  /\ configOk' = configOk /\ paused' = "none" /\ external' = external
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.byHand = FALSE]
  /\ counts' = Advanced([counts EXCEPT !.round = @ + 1, !.deaths = 0, !.gate = 0, !.extra = 1])
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #188. Only an approver's go leaves blocked. It queues a fresh review at the
\* same round, since BLOCKED consumes none.
MaxGoAfterBlocked ==
  /\ state = "blocked"
  /\ state' = "review"
  /\ keep
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #1420. The round steps back one so the re-review counts the stopped round.
ApproverOverrule ==
  /\ state = "capped" \/ (state = "waiting-max" /\ paused = "repeat")
  /\ counts.round >= 1
  /\ state' = "review"
  /\ keep
  /\ flags' = [flags EXCEPT !.enginePending = FALSE]
  /\ counts' = Uncounted([counts EXCEPT !.round = @ - 1, !.deaths = 0])
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #2125. Only an approver's go releases a repeat stop. Bounded at 1 for TLC,
\* as MaxOkAnotherRound: a later go keeps it.
RepeatAnotherRound ==
  /\ state = "waiting-max"
  /\ paused = "repeat"
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.enginePending = FALSE]
  /\ counts' = [counts EXCEPT !.deaths = 0,
       !.extra = IF counts.round >= cap + counts.extra THEN 1 ELSE @]
  /\ QaFollowsHead
  /\ CiFollowsHead

EngineCapGrant ==
  /\ state = "capped"
  /\ flags.enginePending
  /\ ~Conv
  /\ counts.extra = 0
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.enginePending = FALSE]
  /\ counts' = [counts EXCEPT !.deaths = 0, !.extra = 1]
  /\ QaFollowsHead
  /\ CiFollowsHead

EngineCapEscalate ==
  /\ state = "capped"
  /\ flags.enginePending
  /\ flags' = [flags EXCEPT !.enginePending = FALSE]
  /\ UNCHANGED <<state, paused, cap, configOk, counts, external, qa, ci>>

EngineRepeatGrant ==
  /\ state = "waiting-max"
  /\ paused = "repeat"
  /\ flags.enginePending
  /\ state' = "fixing"
  /\ keep
  /\ flags' = [flags EXCEPT !.enginePending = FALSE]
  /\ counts' = [counts EXCEPT !.deaths = 0,
       !.extra = IF counts.round >= cap + counts.extra THEN 1 ELSE @]
  /\ QaFollowsHead
  /\ CiFollowsHead

EngineRepeatEscalate ==
  /\ state = "waiting-max"
  /\ paused = "repeat"
  /\ flags.enginePending
  /\ flags' = [flags EXCEPT !.enginePending = FALSE]
  /\ UNCHANGED <<state, paused, cap, configOk, counts, external, qa, ci>>

\* #611. TLC bounds extra at 1, so a second extra round this way is not modeled.
T1UnsatFix ==
  /\ state = "waiting-max"
  /\ paused = "review"
  /\ counts.round + 1 < cap + counts.extra \/ counts.extra = 0
  /\ state' = "fixing"
  /\ keep
  /\ flags' = flags
  /\ \E low \in Lows :
       counts' = Counted([counts EXCEPT !.round = @ + 1, !.deaths = 0,
         !.extra = IF counts.round + 1 >= cap + counts.extra THEN 1 ELSE @], low)
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #108. A trusted ready at a new head after handoff re-enters review. The
\* approved round counts as completed, so the next review is round + 2, and it
\* must be within the effective cap. #130: the same from merge-queue.
ReenterAfterHandoff ==
  /\ "T2" \notin Omit
  /\ state \in {"handed-off", "merge-queue"}
  /\ cap' \in HandoffCaps
  /\ counts.round + 1 < cap' + counts.extra
  /\ state' = "review"
  /\ configOk' = configOk /\ paused' = "none" /\ external' = external
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.byHand = FALSE]
  /\ QaFollowsHead
  /\ GreenResetsGateOrPending(Advanced([counts EXCEPT !.round = @ + 1, !.deaths = 0, !.updates = 0]))

\* #1197. Max's go under the effective cap reopens a handed-off ticket.
ReopenAfterHandoff ==
  /\ state = "handed-off"
  /\ cap' \in HandoffCaps
  /\ counts.round + 1 < cap' + counts.extra
  /\ state' = "fixing"
  /\ configOk' = configOk /\ paused' = "none" /\ external' = external
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.byHand = FALSE, !.reopenHold = TRUE]
  /\ counts' = Advanced([counts EXCEPT !.round = @ + 1, !.deaths = 0, !.gate = 0])
  /\ QaFollowsHead
  /\ CiFollowsHead

RebaseFrom == RebaseReturnTo \cup {"review", "fixing"}

RebaseQueued ==
  /\ "TRB" \notin Omit
  /\ state \in RebaseFrom
  /\ state' = "fixing"
  /\ cap' \in HandoffCaps
  /\ configOk' = configOk /\ paused' = "none" /\ external' = external
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.byHand = FALSE,
       !.left = IF state \in RebaseReturnTo /\ (state = "capped" \/ (flags.covered /\ ~flags.byHand))
                THEN state ELSE "none",
       !.rebase = IF state = "capped" THEN "capped" ELSE "other", !.enginePending = FALSE]
  /\ counts' = [counts EXCEPT !.deaths = 0, !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #4717. ready._rebase_noop and verdict.carry._carry_retarget_approval
\* restore the saved approval. A capped ticket has no approval to carry.
RebaseReturn ==
  /\ "TRB" \notin Omit
  /\ state = "fixing"
  /\ flags.rebase \in {"capped", "other"}
  /\ flags.left \in RebaseReturnTo
  /\ state' = flags.left
  /\ keep
  /\ flags' = [flags EXCEPT !.left = "none", !.rebase = "none", !.covered = flags.left # "capped"]
  /\ counts' = [counts EXCEPT !.deaths = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

RebaseReady ==
  /\ "TRB" \notin Omit
  /\ state = "fixing"
  /\ flags.rebase \in {"capped", "other"}
  /\ state' = "review"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.rebase = "review", !.left = "none"]
  /\ QaFollowsHead
  /\ GreenResetsGateOrPending(RebaseCounts([counts EXCEPT !.deaths = 0, !.round = RebaseRound]))

StackWaits == state = "ship" /\ flags.covered /\ flags.stack = "parent"

StackHold ==
  /\ StackWaits
  /\ flags' = [flags EXCEPT !.stack = "held"]
  /\ UNCHANGED <<state, paused, cap, configOk, counts, external, qa, ci>>

StackRetarget ==
  /\ "TST" \notin Omit
  /\ StackWaits
  /\ keep
  /\ \/ /\ state' = state
        /\ flags' = [flags EXCEPT !.stack = "none"]
        /\ counts' = counts
        /\ qa' = qa
        /\ ci' = ci
     \/ /\ state' = "review"
        /\ flags' = [flags EXCEPT !.stack = "none", !.covered = FALSE, !.rebase = "review"]
        /\ counts' = IF "StackRound" \in Omit THEN [counts EXCEPT !.round = @ + 1] ELSE counts
        /\ QaFollowsHead
        /\ CiFollowsHead

\* #108. The poll sees the PR merged, by the factory or by hand: merged, with
\* stuck, paused and every counter that marks stuck cleared.
MergeObserved ==
  /\ \/ state \in MergeFrom
     \/ state = "waiting-max" /\ paused # "questions"
  /\ state' = "merged"
  /\ keep
  /\ flags' = [flags EXCEPT !.byHand = ~flags.covered \/ ~QaCovers \/ state \notin
       {"ship", "awaiting-ok", "waiting-external", "handed-off", "merge-queue",
        "updating"} \/ flags.stack # "none" \/ (qa.visual /\ state = "ship"),
       !.reopenHold = FALSE, !.rebase = "none", !.enginePending = FALSE, !.left = "none"]
  /\ counts' = [counts EXCEPT !.gate = 0, !.deaths = 0, !.declines = 0,
       !.planGaps = 0, !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #130. The queue step acts on the head of a repo's merge queue. It squash-
\* merges it when it is clean, CI is green and the approval covers the head.
QueueMerge ==
  /\ "T4" \notin Omit
  /\ state = "merge-queue"
  /\ flags.covered
  /\ state' = "merged"
  /\ keep
  /\ flags' = flags
  /\ counts' = [counts EXCEPT !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #130. The queue head conflicts with base: an update-from-main job is queued.
QueueConflict ==
  /\ "TQ" \notin Omit
  /\ state \in QueueStates
  /\ state' = "updating"
  /\ keep
  /\ flags' = [flags EXCEPT !.left = state]
  /\ counts' = counts
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #130. The PR is closed unmerged.
QueueClosed ==
  /\ "TQ" \notin Omit
  /\ \/ state \in QueueStates
     \/ "TU" \notin Omit /\ state = "updating"
  /\ state' = "abandoned"
  /\ keep
  /\ flags' = [flags EXCEPT !.left = "none"]
  /\ counts' = [counts EXCEPT !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

GoFresh ==
  /\ "T1" \notin Omit
  /\ \/ state = "merge-queue"
     \/ "TU" \notin Omit /\ state = "updating"
  /\ paused' = "none"
  /\ external' = external
  /\ cap' = 0
  /\ configOk' = configOk
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.planOk = FALSE, !.left = "none"]
  /\ counts' = [c \in DOMAIN counts |-> 0]
  /\ qa' = QaReset
  /\ ci' = "none"

QueueGoPlan == GoFresh /\ state' = "planning"

QueueGoBuild == GoFresh /\ state' = "building"

\* #130. The update job's ready. Trivial (each conflict hunk took one side and
\* nothing else changed): the approval is carried to the new head and the
\* ticket goes back to the queue state it left. Otherwise a cross-family
\* re-review at the approved round (the round does not move).
UpdateTrivial ==
  /\ "TU" \notin Omit
  /\ state = "updating"
  /\ state' = flags.left
  /\ keep
  /\ flags' = [flags EXCEPT !.left = "none"]
  /\ counts' = [counts EXCEPT !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

UpdateNonTrivial ==
  /\ "TU" \notin Omit
  /\ state = "updating"
  /\ state' = "review"
  /\ keep
  /\ flags' = [flags EXCEPT !.covered = FALSE, !.left = "none"]
  /\ QaFollowsHead
  /\ GreenResetsGateOrPending([counts EXCEPT !.updates = 0, !.deaths = 0])

UpdateRedHead ==
  /\ "TU" \notin Omit
  /\ state = "updating"
  /\ keep
  /\ flags' = [flags EXCEPT !.left = "none", !.covered = FALSE, !.rebase = "none"]
  /\ counts' = [counts EXCEPT !.gate = @ + 1, !.deaths = 0, !.updates = 0]
  /\ QaFollowsHead
  /\ CiFollowsHead

UpdateCiRed ==
  /\ counts.gate < 2
  /\ state' = "fixing"
  /\ UpdateRedHead

UpdateCiRedStuck ==
  /\ counts.gate = 2
  /\ state' = "stuck"
  /\ UpdateRedHead

UpdateAsk ==
  /\ "TU" \notin Omit
  /\ state = "updating"
  /\ state' = "waiting-max"
  /\ paused' = "updating"
  /\ UNCHANGED <<cap, configOk, flags, counts, external>>
  /\ QaFollowsHead
  /\ CiFollowsHead

\* #130. An update fails (the job fails, its ready is still dirty, or no ready
\* arrives). Once: back to the queue state it left, update_failures = 1.
\* Twice: stuck, update-failed-2.
\* Two exits are not failures: a ready whose PR conflicts after a later merge
\* (#559, update-conflicts-anew) and a ready whose CI is stale after a base
\* workflow change (#2399, update-base-workflow-anew) go back to the queue
\* state with counts and approval unchanged. The model abstracts them: the
\* next QueueConflict re-queues the update with the same counters.
UpdateFailed ==
  /\ "TU" \notin Omit
  /\ state = "updating"
  /\ counts.updates = 0
  /\ state' = flags.left
  /\ keep
  /\ flags' = [flags EXCEPT !.left = "none"]
  /\ counts' = [counts EXCEPT !.updates = 1]
  /\ QaFollowsHead
  /\ CiFollowsHead

UpdateStuck ==
  /\ "TU" \notin Omit
  /\ state = "updating"
  /\ counts.updates = 1
  /\ state' = "stuck"
  /\ keep
  /\ flags' = [flags EXCEPT !.left = "none"]
  /\ counts' = [counts EXCEPT !.updates = 2]
  /\ QaFollowsHead
  /\ CiFollowsHead

UpdateRetry ==
  /\ "TR" \notin Omit
  /\ state = "stuck"
  /\ counts.updates = 2
  /\ state' = "updating"
  /\ keep
  /\ \E q \in QueueStates : flags' = [flags EXCEPT !.left = q]
  /\ counts' = [counts EXCEPT !.updates = 1]
  /\ QaFollowsHead
  /\ CiFollowsHead

QaRunsHere == state = "review" /\ qa.gate

QaStep(from, to) ==
  /\ QaRunsHere
  /\ qa.run = from
  /\ qa' = [qa EXCEPT !.run = to]
  /\ UNCHANGED <<state, paused, cap, configOk, flags, counts, external, ci>>

QaStart ==
  \/ QaStep("none", "running")
  \/ qa.envFails = 1 /\ (QaStep("env-failed", "running") \/ QaStep("blocked", "running"))

QaPass ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ \E v \in {qa.visual, TRUE}: qa' = [qa EXCEPT !.run = "pass", !.visual = v, !.envFails = 0]
  /\ UNCHANGED <<state, paused, cap, configOk, flags, counts, external, ci>>

QaPartial ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ \E v \in {qa.visual, TRUE}: qa' = [qa EXCEPT !.run = "partial", !.visual = v, !.envFails = 0]
  /\ UNCHANGED <<state, paused, cap, configOk, flags, counts, external, ci>>

QaFail ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ qa' = [qa EXCEPT !.run = "fail", !.envFails = 0]
  /\ UNCHANGED <<state, paused, cap, configOk, flags, counts, external, ci>>

QaNotRequired == QaStep("none", "not-required")

QaEnvFail ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ qa.envFails = 0
  /\ qa' = [qa EXCEPT !.run = "env-failed", !.envFails = 1]
  /\ UNCHANGED <<state, paused, cap, configOk, flags, counts, external, ci>>

QaEnvFailPark ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ qa.envFails = 1
  /\ state' = "waiting-max"
  /\ paused' = "qa"
  /\ qa' = [qa EXCEPT !.run = "env-failed", !.envFails = 2]
  /\ UNCHANGED <<cap, configOk, flags, counts, external, ci>>

QaBlocked ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ qa.envFails = 0
  /\ qa' = [qa EXCEPT !.run = "blocked", !.envFails = 1]
  /\ UNCHANGED <<state, paused, cap, configOk, flags, counts, external, ci>>

QaBlockedPark ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ qa.envFails = 1
  /\ state' = "waiting-max"
  /\ paused' = "qa"
  /\ qa' = [qa EXCEPT !.run = "blocked", !.envFails = 2]
  /\ UNCHANGED <<cap, configOk, flags, counts, external, ci>>

QaDriftPark ==
  /\ QaRunsHere
  /\ qa.run = "running"
  /\ state' = "waiting-max"
  /\ paused' = "qa"
  /\ qa' = [qa EXCEPT !.run = "fail", !.envFails = 0]
  /\ UNCHANGED <<cap, configOk, flags, counts, external, ci>>

End ==
  /\ state \in Terminal
  /\ UNCHANGED vars

\* #749. TL: the poll applies Max's Linear moves, before and after process. Before
\* go (questions, or waiting-max on a product question) Linear is not read.
PastGo == state # "waiting-max" \/ paused # "questions"

\* A handoff name parks the ticket. Nothing else changes: round, counters,
\* cap and the paused step stay as they were, for the resume.
LinearHandoff ==
  /\ "TL" \notin Omit
  /\ state \in HandoffFrom
  /\ PastGo
  /\ ~flags.reopenHold
  /\ state' = "handed-off-externally"
  /\ external' = state
  /\ UNCHANGED <<paused, cap, configOk, flags, counts, qa, ci>>

\* A started state that is not a handoff name (In Progress) resumes the
\* recorded state, stuck included.
LinearResume ==
  /\ "TL" \notin Omit
  /\ state = "handed-off-externally"
  /\ state' = external
  /\ external' = "none"
  /\ UNCHANGED <<paused, cap, configOk, flags, counts, qa, ci>>

\* Linear Done or Canceled settles a ticket past go, parked or not. Like a
\* merge (TM) it clears stuck and the paused step.
LinearSettle ==
  /\ "TL" \notin Omit
  /\ state \in LinearFrom
  /\ PastGo
  /\ paused' = "none"
  /\ cap' = cap
  /\ configOk' = configOk
  /\ external' = "none"
  /\ qa' = qa
  /\ ci' = "none"
  /\ counts' = [counts EXCEPT !.gate = 0, !.deaths = 0, !.declines = 0,
       !.planGaps = 0, !.updates = 0]

\* Linear Done: one fresh PR read, merged if the PR merged, else done.
LinearDone ==
  /\ LinearSettle
  /\ state' \in {"merged", "done"}
  /\ flags' = [flags EXCEPT !.byHand = TRUE, !.reopenHold = FALSE, !.rebase = "none", !.enginePending = FALSE,
       !.left = "none"]

LinearCanceled ==
  /\ LinearSettle
  /\ state' = "abandoned"
  /\ flags' = [flags EXCEPT !.reopenHold = FALSE, !.rebase = "none", !.enginePending = FALSE,
       !.left = "none"]

\* #891. Max hands off a ticket that waits on him (answers state=handed-off,
\* approver only). A ticket with a running job is not a source: that job's
\* ready would re-enter review behind him. The move is Max's, not the
\* factory's, so byHand exempts it from the covered-ship rules.
MaxHandoffFrom == {"awaiting-ok", "capped", "blocked", "waiting-external", "stuck"}

T5Handoff ==
  /\ "T5" \notin Omit
  /\ \/ state \in MaxHandoffFrom
     \/ state = "waiting-max" /\ PastGo
  /\ state' = "handed-off"
  /\ keep
  /\ flags' = [flags EXCEPT !.byHand = TRUE, !.reopenHold = FALSE, !.rebase = "none", !.enginePending = FALSE,
       !.left = "none"]
  /\ counts' = [counts EXCEPT !.gate = 0, !.deaths = 0, !.declines = 0,
       !.planGaps = 0, !.updates = 0]
  /\ qa' = QaReset
  /\ CiFollowsHead

\* Every step but Linear's leaves a parked ticket alone.
Factory ==
  \/ IntakeBrief \/ IntakeRefused
  \/ T5Ask \/ T5Answer \/ QaParkAnswered \/ T5Abandon \/ T5Handoff
  \/ T1KindGoPlan \/ T1KindGoBuild
  \/ T1PPlanPosted \/ T1PPlanGapOnce \/ T1PPlanGapStuck \/ T1PPlanMapped
  \/ T1PPlanOverSize \/ T1PPlanAutoSplit
  \/ T2ReadyGreen \/ T2ReadyPending \/ CiSettles \/ T2CiRed \/ T2CiRedStuck \/ T2ReadyCovered
  \/ T6JobRetry \/ T6JobStuck
  \/ T3Revise \/ T3Continue \/ T3Stalled \/ T3Repeat \/ T3Unsat \/ T3ReviseCiRedStuck \/ T7Blocked
  \/ T4Approve \/ T4ApproveQaFail \/ T4ApproveCiRed \/ T4ApproveCiRedStuck \/ T4HeadMoves \/ T4PatchDiffers
  \/ T4ShipMerge \/ T4ShipHandoff \/ T4ShipAfter
  \/ T4Hold \/ T4HoldOk \/ T4HoldUnlabel \/ T4HoldOkQueue \/ T4HoldOkHandoff
  \/ T4HoldPatchDiffers \/ T4HoldBaseUpdate
  \/ T8Ok \/ T8Decline \/ T8DeclineStuck
  \/ T9PostMerge \/ MergedDone \/ T9Pass \/ T9Fail
  \/ MaxOkAnotherRound \/ MaxGoAfterBlocked \/ ReenterAfterHandoff \/ MergeObserved
  \/ T1UnsatFix \/ ApproverOverrule \/ RepeatAnotherRound
  \/ EngineCapGrant \/ EngineCapEscalate \/ EngineRepeatGrant \/ EngineRepeatEscalate
  \/ MaxOkAfterHandoff \/ ReopenAfterHandoff
  \/ T4ShipQueue \/ QueueMerge \/ QueueConflict \/ QueueClosed
  \/ QueueGoPlan \/ QueueGoBuild
  \/ UpdateTrivial \/ UpdateNonTrivial \/ UpdateFailed \/ UpdateStuck
  \/ UpdateCiRed \/ UpdateCiRedStuck \/ UpdateAsk \/ UpdateRetry
  \/ RebaseQueued \/ RebaseReady \/ RebaseReturn
  \/ StackHold \/ StackRetarget
  \/ QaStart \/ QaPass \/ QaPartial \/ QaFail \/ QaNotRequired \/ QaEnvFail \/ QaEnvFailPark \/ QaBlocked \/ QaBlockedPark \/ QaDriftPark
  \/ End

Next ==
  \/ Factory
  \/ LinearHandoff \/ LinearResume \/ LinearDone \/ LinearCanceled

Spec == Init /\ [][Next]_vars

\* The ticket waits on a person or an outside event. A held stacked child
\* waits for its parent PR.
Waiting ==
  \/ state \in {"questions", "blocked", "awaiting-ok", "waiting-external",
       "handed-off", "handed-off-externally"}
  \/ state \in {"capped", "waiting-max"} /\ ~flags.enginePending
  \/ state = "ship" /\ flags.stack = "held"

\* The whole space is too large for a liveness pass in CI's time, so the
\* liveness checks fix CI start mode and stacking at their defaults. A valid
\* config also keeps intake's one way out, which statechart needs to draw a
\* loop in intake.
LiveInit ==
  /\ Init
  /\ configOk
  /\ ~flags.startBeforeCi
  /\ flags.stack = "none"

UnfairSpec == LiveInit /\ [][Next]_vars

\* Weak fairness on each of the factory's own steps: the dispatcher, bot
\* jobs, CI, QA lanes, the merge queue and the rule engine. Steps by people,
\* Linear and outside events are never forced.
LiveSpec ==
  /\ UnfairSpec
  /\ WF_vars(IntakeBrief) /\ WF_vars(IntakeRefused) /\ WF_vars(T5Ask)
  /\ WF_vars(T1PPlanPosted) /\ WF_vars(T1PPlanGapOnce) /\ WF_vars(T1PPlanGapStuck)
  /\ WF_vars(T1PPlanMapped) /\ WF_vars(T1PPlanOverSize) /\ WF_vars(T1PPlanAutoSplit)
  /\ WF_vars(T2ReadyGreen) /\ WF_vars(T2ReadyPending) /\ WF_vars(CiSettles)
  /\ WF_vars(T2CiRed) /\ WF_vars(T2CiRedStuck) /\ WF_vars(T2ReadyCovered)
  /\ WF_vars(T6JobRetry) /\ WF_vars(T6JobStuck) /\ WF_vars(T3Revise)
  /\ WF_vars(T3Continue) /\ WF_vars(T3Stalled) /\ WF_vars(T3Repeat)
  /\ WF_vars(T3Unsat) /\ WF_vars(T3ReviseCiRedStuck) /\ WF_vars(T7Blocked)
  /\ WF_vars(T4Approve) /\ WF_vars(T4ApproveQaFail) /\ WF_vars(T4ApproveCiRed)
  /\ WF_vars(T4ApproveCiRedStuck) /\ WF_vars(T4ShipMerge) /\ WF_vars(T4ShipHandoff)
  /\ WF_vars(T4PatchDiffers) /\ WF_vars(T4ShipAfter) /\ WF_vars(T4Hold)
  /\ WF_vars(T9PostMerge)
  /\ WF_vars(MergedDone) /\ WF_vars(T9Pass) /\ WF_vars(T9Fail)
  /\ WF_vars(EngineCapGrant) /\ WF_vars(EngineCapEscalate) /\ WF_vars(EngineRepeatGrant)
  /\ WF_vars(EngineRepeatEscalate) /\ WF_vars(T4ShipQueue) /\ WF_vars(QueueMerge)
  \* A conflict while waiting on an external approver is an outside event.
  /\ WF_vars(QueueConflict /\ state = "merge-queue")
  /\ WF_vars(UpdateTrivial) /\ WF_vars(UpdateNonTrivial)
  /\ WF_vars(UpdateFailed) /\ WF_vars(UpdateStuck) /\ WF_vars(RebaseReady)
  /\ WF_vars(UpdateCiRed) /\ WF_vars(UpdateCiRedStuck) /\ WF_vars(UpdateAsk)
  /\ WF_vars(StackHold) /\ WF_vars(QaStart) /\ WF_vars(QaPass)
  /\ WF_vars(QaPartial) /\ WF_vars(QaFail) /\ WF_vars(QaNotRequired)
  /\ WF_vars(QaEnvFail) /\ WF_vars(QaEnvFailPark) /\ WF_vars(QaBlocked)
  /\ WF_vars(QaBlockedPark) /\ WF_vars(QaDriftPark)

\* A ticket the factory owns leaves its state or hands it to a person.
NoSilentStall ==
  \A s \in States \ Terminal : (state = s /\ ~Waiting) ~> (state # s \/ Waiting)

ExternalWaitEnds == (state = "waiting-external") ~> (state # "waiting-external")

\* Every wait has a step out of it: an answer, a merge, Linear, an abandon.
WaitingHasEscape == Waiting => ENABLED (Next /\ ~Waiting')

\* The state a parked ticket keeps for its resume; any other ticket's own.
Prior == IF state = "handed-off-externally" THEN external ELSE state

QuestionsBeforeBuilding ==
  state \in AfterGo => flags.questionsDone

QuestionResumes ==
  /\ Prior = "waiting-max" =>
       paused \in {"questions", "building", "fixing", "review", "qa", "repeat", "updating"}
  /\ Prior # "waiting-max" => paused = "none"
  /\ paused = "questions" => ~flags.questionsDone /\ cap = 0
  /\ paused = "building" => flags.questionsDone /\ cap = 0
  /\ paused = "fixing" => flags.questionsDone /\ cap \in {1, 3}
  /\ paused = "review" => flags.questionsDone /\ cap \in {1, 3}
  /\ paused = "qa" => flags.questionsDone /\ cap \in {1, 3}
  /\ paused = "repeat" => flags.questionsDone /\ cap \in {1, 3} /\ counts.round >= 1
  /\ paused = "updating" =>
       flags.questionsDone /\ cap \in {1, 3} /\ flags.left \in QueueStates

MappedBeforeBuilding ==
  /\ state \in {"planning", "plan-check"} => flags.questionsDone /\ ~flags.planOk
  /\ flags.planOk => state \notin {"intake", "refused", "questions", "planning", "plan-check"}

InUpdate == Prior = "updating" \/ (Prior = "waiting-max" /\ paused = "updating")

CountersBounded ==
  /\ cap = 0 => counts.round = 0 /\ counts.extra = 0
  /\ cap \in {1, 3} => counts.round <= cap + counts.extra + 1
  /\ counts.gate = 3 => Prior = "stuck"
  /\ counts.declines = 3 => Prior = "stuck"
  /\ counts.planGaps = 2 => Prior = "stuck"
  /\ counts.deaths = 2 => Prior = "stuck"
  /\ counts.updates = 2 => Prior = "stuck"
  /\ counts.updates = 1 => InUpdate \/ Prior \in QueueStates
  /\ InUpdate => flags.left \in QueueStates
  /\ flags.left # "none" => InUpdate \/ flags.rebase \in {"capped", "other"}
  /\ ~Conv => counts.flat = 0 /\ counts.revised = 0
  /\ counts.revised = 0 => counts.flat = 0
  /\ counts.round = 0 => counts.revised = 0
  /\ paused = "qa" =>
       \/ qa.run \in {"env-failed", "blocked"} /\ qa.envFails = 2
       \/ qa.run = "fail" /\ qa.envFails < 2
  /\ qa.envFails = 2 => Prior \in {"waiting-max", "merged", "post-merge", "done", "abandoned"}
  /\ ~qa.gate => qa.run = "none" /\ qa.envFails = 0 /\ ~qa.visual

ContradictoryConfigNeverRuns ==
  ~configOk => state \in {"intake", "refused"}

\* A hand merge (MergeObserved before a covered ship) is Max's, not the factory's.
ShipPinnedToCoveredHead ==
  state \in Covered => flags.covered \/ flags.byHand

QaResultFromRun ==
  [][/\ qa'.run = "pass" /\ qa.run # "pass" => qa.run = "running"
     /\ qa'.run = "partial" /\ qa.run # "partial" => qa.run = "running"
     /\ qa'.run = "blocked" /\ qa.run # "blocked" => qa.run = "running"
     /\ qa'.run = "not-required" /\ qa.run # "not-required" => qa.run = "none"]_vars

QaRunsInReview ==
  [][/\ qa'.run \notin {"none", qa.run} => state = "review"
     /\ state = "review" /\ state' = "ship" => QaCovers]_vars

VisualHoldNeedsOk ==
  [][/\ qa.visual => qa'.visual
     /\ qa.visual /\ state = "ship" /\ state' \in {"merged", "merge-queue", "handed-off"}
          => flags'.byHand]_vars

ShipNeedsCoveredQa ==
  qa.gate /\ state \in Covered /\ ~flags.byHand => qa.run \in {"pass", "partial", "not-required"}

CapAtReview ==
  /\ Prior \in {"intake", "refused", "questions", "planning", "plan-check", "building"}
       => cap = 0
  /\ Prior \in ReviewAndAfter /\ ~flags.byHand => cap \in {1, 3}

Phase1T9Off ==
  ~AllowPostMerge => state # "post-merge"

\* Each decided row is enabled in the state the table names.
\* A fixture that puts "T1" in Omit makes T1KindGo false.

T1KindGo ==
  state = "questions" => ENABLED T1KindGoBuild /\ ENABLED T1KindGoPlan

T1PDecided ==
  /\ state = "planning" => ENABLED T1PPlanPosted
  /\ state = "plan-check" /\ counts.planGaps = 0 =>
       ENABLED T1PPlanGapOnce /\ ENABLED T1PPlanMapped /\ ENABLED T1PPlanOverSize
       /\ ENABLED T1PPlanAutoSplit
  /\ state = "plan-check" /\ counts.planGaps = 1 =>
       ENABLED T1PPlanGapStuck /\ ENABLED T1PPlanMapped /\ ENABLED T1PPlanOverSize
       /\ ENABLED T1PPlanAutoSplit

T2Decided ==
  /\ state = "building" \/ (state = "fixing" /\ flags.rebase = "none") => ENABLED T2ReadyGreen
  /\ state \in {"building", "fixing"} /\ counts.gate < 2 => ENABLED T2CiRed
  /\ state \in {"building", "fixing"} /\ counts.gate = 2 => ENABLED T2CiRedStuck
  /\ state = "fixing" /\ flags.covered /\ QaCovers => ENABLED T2ReadyCovered

T3Decided ==
  state \in {"review", "awaiting-ok"} /\ ReviseReadsCi =>
    (ENABLED T3Revise \/ ENABLED T3Continue) /\ ENABLED T3Unsat

RepeatDecided ==
  /\ state \in {"review", "awaiting-ok"} /\ (~Conv \/ counts.revised = 1) => ENABLED T3Repeat
  /\ state = "waiting-max" /\ paused = "repeat" =>
       /\ ENABLED RepeatAnotherRound /\ ENABLED ApproverOverrule
       /\ ~ENABLED T5Answer /\ ~ENABLED QaParkAnswered /\ ~ENABLED T1UnsatFix

EngineDecided ==
  /\ state = "capped" /\ flags.enginePending /\ ~Conv /\ counts.extra = 0 =>
       ENABLED EngineCapGrant
  /\ state = "capped" /\ flags.enginePending => ENABLED EngineCapEscalate
  /\ state = "waiting-max" /\ paused = "repeat" /\ flags.enginePending =>
       ENABLED EngineRepeatGrant /\ ENABLED EngineRepeatEscalate
  /\ ~flags.enginePending =>
       /\ ~ENABLED EngineCapGrant /\ ~ENABLED EngineRepeatGrant
       /\ ~ENABLED EngineCapEscalate /\ ~ENABLED EngineRepeatEscalate

EngineEscalatesConvergence ==
  Conv => ~ENABLED EngineCapGrant

EngineScopedToStops ==
  flags.enginePending => Prior = "capped" \/ (Prior = "waiting-max" /\ paused = "repeat")

T4Decided ==
  /\ state = "review" /\ ci = "green" /\ QaCovers => ENABLED T4Approve
  /\ state = "review" /\ counts.gate < 2 /\ (~flags.startBeforeCi \/ ci = "red") => ENABLED T4ApproveCiRed
  /\ state = "review" /\ ci = "red-counted" => ENABLED T4ApproveCiRed
  /\ state = "ship" /\ flags.stack # "held" => ENABLED T4PatchDiffers
  /\ state = "ship" /\ flags.covered /\ flags.stack = "none" =>
       /\ ENABLED T4ShipAfter /\ ENABLED T4Hold
       /\ ~qa.visual => ENABLED T4ShipMerge /\ ENABLED T4ShipHandoff /\ ENABLED T4ShipQueue
  /\ state = "awaiting-ok" => ENABLED T4HoldPatchDiffers
  /\ state = "awaiting-ok" /\ flags.covered =>
       /\ ENABLED T4HoldOk /\ ENABLED T4HoldOkQueue /\ ENABLED T4HoldOkHandoff
       /\ ENABLED T4HoldUnlabel <=> ~qa.visual

QaDecided ==
  /\ state = "review" /\ qa.gate =>
       /\ qa.run = "none" => ENABLED QaStart /\ ENABLED QaNotRequired
       /\ qa.run = "running" => ENABLED QaFail /\ ENABLED QaDriftPark
       /\ qa.run = "running" =>
            /\ ENABLED (QaPass /\ qa'.visual = qa.visual) /\ ENABLED (QaPass /\ qa'.visual)
            /\ ENABLED (QaPartial /\ qa'.visual = qa.visual) /\ ENABLED (QaPartial /\ qa'.visual)
       /\ qa.run = "running" /\ qa.envFails = 0 => ENABLED QaEnvFail /\ ENABLED QaBlocked
       /\ qa.run = "running" /\ qa.envFails = 1 => ENABLED QaEnvFailPark /\ ENABLED QaBlockedPark
       /\ qa.run \in {"env-failed", "blocked"} => ENABLED QaStart
       /\ qa.run = "fail" /\ ci = "green" => ENABLED T4ApproveQaFail
  /\ state = "waiting-max" /\ paused = "qa" => ENABLED QaParkAnswered

T5Decided ==
  /\ state \in {"questions", "building", "fixing"} => ENABLED T5Ask
  /\ state = "waiting-max" /\ paused \notin {"qa", "repeat"} => ENABLED T5Answer
  /\ state = "waiting-max" => ENABLED T5Abandon
  /\ state \in MaxHandoffFrom \/ (state = "waiting-max" /\ PastGo) => ENABLED T5Handoff

T6Decided ==
  /\ state \in JobStates /\ counts.deaths = 0 => ENABLED T6JobRetry
  /\ state \in JobStates /\ counts.deaths = 1 => ENABLED T6JobStuck

T7Decided ==
  /\ state = "intake" /\ ~configOk => ENABLED IntakeRefused
  /\ state = "review" => ENABLED T7Blocked

T8Decided ==
  /\ state = "waiting-external" => ENABLED T8Ok
  /\ T8Waiting /\ counts.declines < 2 => ENABLED T8Decline
  /\ T8Waiting /\ counts.declines = 2 => ENABLED T8DeclineStuck

HandedOffDecided ==
  /\ state = "handed-off" => ENABLED MergeObserved
  /\ state = "handed-off" /\ cap = 0 => ENABLED ReenterAfterHandoff
  /\ state = "handed-off" /\ counts.round + 1 < cap + counts.extra =>
       ENABLED ReenterAfterHandoff
  /\ state = "handed-off" /\ cap = 0 => ENABLED ReopenAfterHandoff
  /\ state = "handed-off" /\ counts.round + 1 < cap + counts.extra =>
       ENABLED ReopenAfterHandoff
  /\ state = "handed-off" /\ counts.round + 1 >= cap + counts.extra
     /\ counts.extra = 0 => ENABLED MaxOkAfterHandoff

\* #118. Leaving handoff for more work counts the approved round as completed.
HandoffCountsApprovedRound ==
  [][MaxOkAfterHandoff \/ ReenterAfterHandoff \/ ReopenAfterHandoff
       => counts'.round = counts.round + 1]_vars

RepeatCountsStoppedRound ==
  [][/\ (T3Repeat /\ counts.extra = 0) => counts'.round = counts.round + 1
     /\ (ApproverOverrule /\ paused = "repeat") => counts'.round = counts.round - 1]_vars

ConvergenceDecided ==
  state \in {"review", "awaiting-ok"} =>
    /\ ENABLED (T3Revise /\ state' = "fixing") <=> ReviseReadsCi /\ ~AtCap
    /\ ENABLED (T3Revise /\ state' = "capped") <=> ReviseReadsCi /\ AtCap /\ (~Conv \/ flags.rebase = "review")
    /\ ENABLED T3Continue <=> ReviseReadsCi /\ AtCap /\ Conv /\ flags.rebase # "review"
    /\ ENABLED T3Stalled <=> ReviseReadsCi /\ Conv /\ counts.flat >= 1
    /\ ENABLED T3Repeat <=> ~Conv \/ counts.revised = 1

\* A step rule: fixing with flat = 2 is legal after a repeat release or an unsat fix.
StalledStops ==
  [][Conv /\ (T3Revise \/ T3Continue) => counts'.flat < 2]_vars

ContinueNeverCaps ==
  [][(/\ Conv
      /\ state \in {"review", "awaiting-ok"}
      /\ state' = "capped"
      /\ flags.rebase # "review")
     => counts.flat >= 1 /\ counts'.flat = 2]_vars

RebaseDecided ==
  /\ state \in RebaseFrom => ENABLED RebaseQueued
  /\ state = "fixing" /\ flags.rebase \in {"capped", "other"} => ENABLED RebaseReady

RebaseReturns ==
  state = "fixing" /\ flags.left \in RebaseReturnTo =>
    ENABLED (RebaseReturn /\ state' = flags.left /\ flags'.covered = (flags.left # "capped"))

StackDecided ==
  StackWaits => ENABLED StackRetarget /\ ENABLED StackHold

StackSpendsNoRound ==
  [][StackRetarget => counts'.round = counts.round /\ counts'.extra = counts.extra]_vars

RebaseSpendsNoRound ==
  [][(RebaseQueued \/ RebaseReturn) => counts'.round = counts.round /\ counts'.extra = counts.extra]_vars

UpdateMove ==
  \/ QueueConflict \/ UpdateTrivial \/ UpdateNonTrivial \/ UpdateFailed \/ UpdateStuck
  \/ UpdateCiRed \/ UpdateCiRedStuck \/ UpdateAsk \/ UpdateRetry

UpdateSpendsNoRound ==
  [][UpdateMove => counts'.round = counts.round /\ counts'.extra = counts.extra]_vars

RebaseInFlight ==
  /\ flags.rebase \in {"capped", "other"} =>
       Prior = "fixing" \/ (Prior = "waiting-max" /\ paused = "fixing")
  /\ flags.rebase = "review" => Prior = "review" \/ (Prior = "waiting-max" /\ paused = "qa")

RebaseKeepsExtra ==
  [][flags.rebase # "none" => counts'.extra = counts.extra]_vars

RebaseReviewsAtR ==
  [][(/\ flags.rebase \in {"capped", "other"}
      /\ flags'.rebase \notin {"capped", "other"}
      /\ state' \in {"review", "fixing"})
     => counts'.round = RebaseRound]_vars

ReopenHoldOnlyAtWork ==
  flags.reopenHold => state \in HandoffFrom

NoShipIntoParent ==
  state \in Covered /\ flags.stack # "none" => flags.byHand

StartsJob == state' \in JobStates \/ (qa.run # "running" /\ qa'.run = "running")

StackHeldStartsNoJob ==
  flags.stack = "held" => ~ENABLED (Factory /\ StartsJob)

\* #130. A ticket in merge-queue can always leave it: merged, abandoned,
\* updating, or back to work on a go or a ready.
MergeQueueDecided ==
  /\ state = "merge-queue" =>
       /\ ENABLED QueueMerge /\ ENABLED MergeObserved
       /\ ENABLED QueueClosed /\ ENABLED QueueConflict
       /\ ENABLED QueueGoPlan /\ ENABLED QueueGoBuild
  /\ state = "merge-queue" /\ counts.round + 1 < cap + counts.extra =>
       ENABLED ReenterAfterHandoff

UpdateDecided ==
  /\ state = "waiting-external" => ENABLED QueueConflict /\ ENABLED QueueClosed
  /\ state = "updating" =>
       /\ ENABLED UpdateTrivial /\ ENABLED UpdateNonTrivial /\ ENABLED MergeObserved
       /\ ENABLED UpdateAsk /\ ENABLED QueueClosed
       /\ ENABLED QueueGoPlan /\ ENABLED QueueGoBuild
  /\ state = "updating" /\ counts.gate < 2 => ENABLED (UpdateCiRed /\ counts'.gate = counts.gate + 1)
  /\ state = "updating" /\ counts.gate = 2 => ENABLED (UpdateCiRedStuck /\ counts'.gate = 3)
  /\ state = "updating" /\ counts.updates = 0 => ENABLED UpdateFailed
  /\ state = "updating" /\ counts.updates = 1 => ENABLED UpdateStuck
  /\ state = "stuck" /\ counts.updates = 2 =>
       ENABLED (UpdateRetry /\ state' = "updating" /\ counts'.updates = 1)

T9Decided ==
  /\ AllowPostMerge /\ state = "merged" => ENABLED T9PostMerge
  /\ state = "merged" => ENABLED MergedDone
  /\ state = "post-merge" => ENABLED T9Pass /\ ENABLED T9Fail

\* #749. A parked ticket remembers the state it left, and only Linear moves
\* it: no read, claim, retry, round or wake acts on it meanwhile.
ExternalKeepsPrior ==
  /\ state = "handed-off-externally" => external \in HandoffFrom
  /\ state # "handed-off-externally" => external = "none"
  /\ state = "handed-off-externally" => ~ENABLED Factory

HandedOffExternallyDecided ==
  /\ state \in HandoffFrom /\ PastGo /\ ~flags.reopenHold => ENABLED LinearHandoff
  /\ state \in LinearFrom /\ PastGo => ENABLED LinearDone /\ ENABLED LinearCanceled
  /\ state = "handed-off-externally" => ENABLED LinearResume

\* #749. Parking and resuming leaves the ticket as the hand-off found it:
\* the same state, round, counters, cap and paused step.
ResumeRestores ==
  [][ /\ state' = "handed-off-externally"
           => UNCHANGED <<paused, cap, configOk, flags, counts, ci>>
      /\ state = "handed-off-externally"
         /\ state' \notin {"handed-off-externally", "merged", "done", "abandoned"}
           => /\ state' = external
              /\ UNCHANGED <<paused, cap, configOk, flags, counts, ci>> ]_vars

CiAtReviewedHead ==
  /\ ci # "none" <=> HeadHeld
  /\ ~flags.startBeforeCi => ci \in {"none", "green"}

ReadyRecordsGreen ==
  [][(T2ReadyGreen \/ T2ReadyCovered \/ RebaseReady \/ ReenterAfterHandoff \/ UpdateNonTrivial)
       /\ ci' # "pending" => ci' = "green"]_vars

ParkKeepsCi ==
  [][/\ HoldsHead(state, paused) /\ state' = "waiting-max" => ci' = ci
     /\ state = "waiting-max" /\ state' \in ReviewedHead => ci' = ci]_vars

ShipNeedsGreenCi ==
  state \in {"ship", "awaiting-ok"} /\ flags.covered => ci = "green"

PendingReviewNeedsKey ==
  ci = "pending" =>
    /\ flags.startBeforeCi
    /\ Prior \in {"review", "blocked"} \/ (Prior = "waiting-max" /\ paused \in {"review", "qa", "repeat"})

StartBeforeCiDecided ==
  /\ flags.startBeforeCi /\ state \in {"building", "fixing"} /\ flags.rebase = "none"
       => ENABLED T2ReadyPending
  /\ flags.startBeforeCi =>
       /\ ENABLED ReenterAfterHandoff =>
            ENABLED (ReenterAfterHandoff /\ ci' = "pending" /\ counts'.gate = counts.gate)
       /\ ENABLED RebaseReady =>
            ENABLED (RebaseReady /\ ci' = "pending" /\ counts'.gate = counts.gate)
       /\ ENABLED UpdateNonTrivial =>
            ENABLED (UpdateNonTrivial /\ ci' = "pending" /\ counts'.gate = counts.gate)
       /\ ENABLED T4PatchDiffers =>
            ENABLED (T4PatchDiffers /\ ci' = "pending" /\ counts' = counts)
       /\ ENABLED T4HoldPatchDiffers =>
            ENABLED (T4HoldPatchDiffers /\ ci' = "pending" /\ counts' = counts)
  /\ state = "review" /\ ci = "pending" =>
       /\ ENABLED (CiSettles /\ ci' = "green") /\ ENABLED (CiSettles /\ ci' = "red")
       /\ ENABLED T3Unsat /\ ENABLED T7Blocked
       /\ ~ENABLED T4Approve /\ ~ENABLED T4ApproveCiRed
       /\ ~ENABLED T3Revise /\ ~ENABLED T3Continue /\ ~ENABLED T3Stalled
  /\ state = "review" /\ flags.startBeforeCi /\ ci = "red" /\ counts.gate < 2 =>
       /\ ENABLED (T4ApproveCiRed /\ state' = "fixing" /\ counts'.round = counts.round)
       /\ ENABLED ((T3Revise \/ T3Continue) /\ counts'.gate = counts.gate + 1)
       /\ ~ENABLED T4Approve
  /\ state = "review" /\ ci = "red" /\ counts.gate = 2 =>
       ENABLED T4ApproveCiRedStuck /\ ENABLED T3ReviseCiRedStuck
  /\ state = "review" /\ ci = "red-counted" =>
       /\ ENABLED (T4ApproveCiRed /\ counts'.gate = counts.gate)
       /\ ~ENABLED T4Approve /\ ~ENABLED T4ApproveCiRedStuck /\ ~ENABLED T3ReviseCiRedStuck

\* Without start_before_ci the held CI is already green (CiAtReviewedHead).
ResumeKeepsCi ==
  [][(flags.startBeforeCi /\ state \in {"blocked", "capped"} /\ state' = "review") => ci' = ci]_vars

\* Only a green read resets the consecutive-red gate, not a go that grants a round.
GrantKeepsGate ==
  [][(state \in {"capped", "waiting-max"} /\ state' = "fixing") => counts'.gate = counts.gate]_vars

RedCountedOnce ==
  [][(ci = "red-counted") => counts'.gate <= counts.gate]_vars

ChartEdges ==
  /\ state = "intake" /\ configOk => ENABLED IntakeBrief
  /\ state = "planning" => ENABLED T1PPlanPosted
  /\ state = "plan-check" /\ counts.planGaps = 0 =>
       ENABLED T1PPlanGapOnce /\ ENABLED T1PPlanMapped /\ ENABLED T1PPlanOverSize
       /\ ENABLED T1PPlanAutoSplit
  /\ state = "plan-check" /\ counts.planGaps = 1 =>
       ENABLED T1PPlanGapStuck /\ ENABLED T1PPlanMapped /\ ENABLED T1PPlanOverSize
       /\ ENABLED T1PPlanAutoSplit
  /\ state = "capped" => ENABLED MaxOkAnotherRound
  /\ state = "capped" /\ counts.round >= 1 => ENABLED ApproverOverrule
  /\ state = "blocked" => ENABLED MaxGoAfterBlocked

\* Drawing bound for the Mermaid chart. The full configs explore every interleaving.
\* This keeps TLC under statechart's 500-state drawing limit and still reaches
\* every section 4.1 name. T1PPlanMapped is in the picture: a mapped plan may
\* enter building. One risk cap. A CI-red streak and a job-death streak are
\* not stacked, and the mapped plan does not replay those streaks. Max's extra
\* round is drawn up to the fixing it starts.
GatedFirstRoundToQaPark ==
  /\ configOk
  /\ ~flags.planOk
  /\ flags.stack = "none"
  /\ flags.rebase = "none"
  /\ qa.run \notin {"partial", "blocked"}
  /\ [counts EXCEPT !.round = 0] = [c \in DOMAIN counts |-> 0]
  /\ qa.visual => qa.run = "pass" /\ state \in {"review", "ship", "awaiting-ok"}
  /\ \/ /\ counts.round = 0
        /\ state \in {"intake", "questions", "building", "review", "waiting-max"}
        /\ state = "waiting-max" => paused = "qa" /\ qa.envFails \in {0, 2}
     \/ counts.round = 0 /\ state \in {"ship", "awaiting-ok"} /\ flags.covered /\ qa.visual
     \/ /\ counts.round = 1
        /\ \/ state = "fixing" /\ qa.run = "fail" /\ qa.envFails = 0
           \/ state = "review" /\ qa.run = "none" /\ qa.envFails = 0
     \/ /\ counts.round = 2
        /\ \/ state = "fixing" /\ qa.run = "none" /\ qa.envFails = 0
           \/ state = "review" /\ qa.run \in {"none", "running", "fail"} /\ qa.envFails = 0
     \/ /\ counts.round = 3
        /\ state = "capped" /\ qa.run = "fail" /\ qa.envFails = 0

\* statechart orders the states of one depth by their TLC text, so this ticket
\* is high risk: its states sort after every rounds state, and every rounds id
\* and arrow order keeps its place. It is not QA-gated, since QA in review would
\* multiply its review states. RoundsSlice draws the gated first round.
ConvergenceToStall ==
  /\ configOk
  /\ ~qa.gate
  /\ ~flags.planOk
  /\ ~flags.reopenHold
  /\ ~flags.covered
  /\ flags.rebase = "none"
  /\ flags.stack = "none"
  /\ cap \in {0, 3}
  /\ counts.gate = 0
  /\ counts.deaths = 0
  /\ state \in {"intake", "questions", "building", "review", "fixing", "capped"}

\* statechart orders the states of one depth by their TLC text, and key-on
\* states sort after key-off ones (FALSE < TRUE), so every existing node id
\* keeps its place.
StartBeforeCiToStuck ==
  /\ configOk
  /\ ~qa.gate
  /\ ~Conv
  /\ flags.stack = "none"
  /\ ~flags.covered \/ state = "stuck"
  /\ flags.rebase = "none"
  /\ cap \in {0, 3}
  /\ counts.deaths = 0
  /\ ci # "green"
  /\ state \in {"intake", "questions", "building", "review", "fixing", "stuck"}
  /\ state = "stuck" => cap = 3
  /\ state = "review" /\ counts.round = 0 => counts.gate \in {0, 2}
  /\ counts.round = 1 => ci \in {"none", "pending"} /\ counts.gate = 1
  /\ counts.round <= 1

RoundsSlice ==
  /\ ~qa.gate \/ GatedFirstRoundToQaPark
  /\ counts.extra = 0 \/ state = "fixing"
  /\ ~flags.reopenHold \/ (state = "fixing" /\ counts.gate = 0 /\ counts.deaths = 0)
  /\ cap \in {0, 3}
  /\ counts.deaths = 0 \/ counts.gate = 0
  /\ flags.rebase = "none" \/ counts.gate = 0
  /\ flags.stack = "none" \/ state \in {"intake", "questions", "building", "review", "ship"}
  /\ \/ ~flags.planOk
     \/ /\ counts.round = 0
        /\ counts.declines = 0
        /\ counts.gate = 0
        /\ counts.deaths = 0

ChartSlice ==
  /\ ~flags.enginePending
  /\ IF flags.startBeforeCi THEN StartBeforeCiToStuck ELSE IF Conv THEN ConvergenceToStall ELSE RoundsSlice

\* Drawing bound for Linear's hand-off (TL). The chart draws the incident
\* shapes: a capped or stuck ticket parked and resumed. Section 4.1 states the
\* rule for every other state in prose. Only a ticket with no decline, and a
\* stuck one stuck in its first round with no CI-red streak or plan gap, is
\* parked here, to stay under statechart's 500-state drawing limit. This names states, not actions: a
\* constraint on LinearDone would also drop the merge steps it shares.
ChartLinear ==
  state' = "handed-off-externally" /\ state # "handed-off-externally" =>
    /\ state \in {"capped", "stuck"}
    /\ counts.declines = 0
    /\ state = "capped" \/ (counts.round = 0 /\ counts.gate = 0 /\ counts.planGaps = 0)

\* Drawing bound for abandoned (#891). A dropped ticket is a leaf, and its
\* every round and counter was a state of its own. Drawing only first-round
\* drops keeps every arrow into abandoned and leaves room under statechart's
\* 500-state drawing limit for Max's hand-off.
ChartAbandoned ==
  state' = "abandoned" /\ state # "abandoned" => counts.round = 0

\* Drawing bound for kind=rebase (#1404). A rebase from round 0 lands in a
\* fixing no other step reaches, and its every successor is a new state, so
\* only rebases after a REVISE are drawn, to stay under statechart's
\* 500-state drawing limit. The rebase in fixing is a self-loop the chart
\* does not draw. Naming RebaseQueued here bounds nothing under TLC 1.7.4, so
\* the constraint names the step's effect.
ChartRebase ==
  /\ (/\ state' = "fixing"
      /\ state \in RebaseFrom
      /\ ~flags'.covered
      /\ counts'.round = counts.round
      /\ counts'.extra = counts.extra
      /\ counts'.gate = 0
      /\ counts'.deaths = 0)
     => state # "fixing" /\ (counts.round = 1 \/ state = "capped")
  /\ flags.rebase = "none" \/ (state' = flags.left /\ flags'.rebase = "none")

\* #4719, #4721, #4793. Draw first-round updates on the direct build path,
\* without declining out of updating, to stay under statechart's 500-state
\* drawing limit.
ChartUpdate ==
  /\ state' = "updating" /\ state # "updating" =>
       state # "stuck" /\ counts.round = 0 /\ ~flags.planOk
  /\ state = "updating" => counts'.declines <= counts.declines

====
