---- MODULE CiResume ----
EXTENDS Orchestrator

VARIABLES reds, readHead

\* Only the round-0 head is ever green here: every later ready is pending and
\* settles red. So a ship past round 0 shipped on CI nobody saw green.
ProbeInit ==
  /\ Init
  /\ configOk
  /\ flags.startBeforeCi
  /\ ~Conv
  /\ reds = 0
  /\ readHead = FALSE

NewHead ==
  \/ T2ReadyGreen /\ counts.round = 0 /\ cap' = 3
  \/ T2ReadyPending /\ counts.round > 0

Verdict ==
  \/ T3Revise \/ T3ReviseCiRedStuck
  \/ T4Approve \/ T4ApproveCiRed \/ T4ApproveCiRedStuck

Resume == T7Blocked \/ MaxGoAfterBlocked \/ ApproverOverrule \/ MaxOkAnotherRound

ReadsRed == Verdict /\ ci # "green"

ProbeNext ==
  /\ \/ IntakeBrief \/ T1KindGoBuild \/ NewHead \/ Verdict \/ Resume
     \/ CiSettles /\ ci' = "red"
  /\ readHead' = IF NewHead THEN FALSE ELSE readHead \/ ReadsRed
  /\ reds' = IF ReadsRed /\ ~readHead THEN reds + 1 ELSE reds

ShipOnlyOnGreenHead == state = "ship" => counts.round = 0

GateCountsRedHeads == counts.gate = reds

ThirdRedStops == reds >= 3 => state = "stuck"
====
