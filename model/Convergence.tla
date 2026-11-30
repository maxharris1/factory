---- MODULE Convergence ----
EXTENDS Orchestrator

VARIABLES hist, unpinned, rebased

Slots == 1..6

Accepted == T3Revise \/ T3Continue \/ T3Stalled \/ T3Repeat \/ T1UnsatFix

Kind == IF counts'.flat = 0 THEN "low" ELSE "flat"

Recorded ==
  [n \in Slots |->
     IF n = counts.round + 1 THEN Kind
     ELSE IF n > counts.round + 1 THEN "none" ELSE hist[n]]

Rewound == [n \in Slots |-> IF n > counts'.round THEN "none" ELSE hist[n]]

Reviewing == {"review", "awaiting-ok"}

ProbeInit ==
  /\ Init
  /\ Conv
  /\ ~qa.gate
  /\ hist = [n \in Slots |-> "none"]
  /\ unpinned = TRUE
  /\ rebased = FALSE

ProbeNext ==
  /\ Next
  /\ unpinned' = (unpinned /\ ~(Accepted /\ counts'.round # counts.round + 1))
  /\ hist' = IF Accepted THEN Recorded
             ELSE IF counts'.round < counts.round THEN Rewound
             ELSE hist
  /\ rebased' = /\ Prior' \in Reviewing
                /\ \/ RebaseReady
                   \/ StackRetarget /\ state' = "review"
                   \/ rebased /\ Prior \in Reviewing

RECURSIVE Flat(_)
Flat(r) ==
  IF \A n \in 1..r : hist[n] = "none" THEN 0
  ELSE LET m == CHOOSE n \in 1..r : hist[n] # "none" /\ \A k \in n + 1..r : hist[k] = "none"
       IN IF hist[m] = "low" THEN 0 ELSE IF Flat(m - 1) >= 1 THEN 2 ELSE 1

EarlierRevises ==
  unpinned /\ state \in Reviewing =>
    /\ counts.revised = IF \E n \in 1..counts.round : hist[n] # "none" THEN 1 ELSE 0
    /\ counts.flat = Flat(counts.round)

RebaseReviewGetsNoRound ==
  rebased /\ state \in Reviewing => ~ENABLED T3Continue
====
