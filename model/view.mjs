export const title = "Ticket loop";

export const colors = {
  Ask: "blue",
  Plan: "purple",
  Build: "orange",
  Review: "yellow",
  Ship: "teal",
  Stop: "tan",
};

export const state = (v) => v.state;

export const group = (v) => {
  const name = v.state;
  if (name === "intake" || name === "questions" || name === "waiting-max") return "Ask";
  if (name === "planning" || name === "plan-check") return "Plan";
  if (name === "building" || name === "fixing") return "Build";
  if (name === "review" || name === "capped") return "Review";
  if (
    name === "ship" ||
    name === "waiting-external" ||
    name === "awaiting-ok" ||
    name === "merged" ||
    name === "handed-off" ||
    name === "merge-queue" ||
    name === "updating" ||
    name === "post-merge" ||
    name === "done"
  ) {
    return "Ship";
  }
  return "Stop";
};

export const step = (action, from, to) => {
  if (action === "End") return null;
  if (action === "IntakeRefused") return "project config invalid";
  if (action === "IntakeBrief") return "brief and acceptance criteria posted";
  if (action === "T5Ask") return "a product question";
  if (action === "T5Answer" && to.state === "questions") return "Max answers";
  if (action === "T5Answer" && to.state === "updating") return "answer, the update resumes";
  if (action === "T5Answer") return "answer, same step resumes";
  if (action === "T5Abandon") return "Max drops it";
  if (action === "T5Handoff") return "Max hands it off (answers state=handed-off)";
  if (action === "T1KindGoPlan") return "kind=go, queue plan";
  if (action === "T1KindGoBuild") return "kind=go, queue build";
  if (action === "T1PPlanPosted") return "trusted builder posts kind=plan";
  if (action === "T1PPlanGapOnce") return "an acceptance criterion is unmapped";
  if (action === "T1PPlanGapStuck") return "gaps a second time";
  if (action === "T1PPlanMapped") return "every acceptance criterion mapped";
  if (action === "T1PPlanOverSize") return "plan over the size line, the split goes to Max";
  if (action === "T1PPlanAutoSplit") return "plan over the size line with a split, file the parts";
  if (action === "T2ReadyGreen") return "ready, CI green";
  if (action === "T2ReadyPending") return "ready, CI pending, start_before_ci";
  if (action === "T2CiRed") return "CI red, fix";
  if (action === "T2CiRedStuck") return "CI red three times";
  if (action === "T2ReadyCovered") return "ready at the approved patch, CI green";
  if (action === "T6JobRetry") return "job dies, retry once";
  if (action === "T6JobStuck") return "job dies twice (T6)";
  if (action === "T3Revise" && from.ci === "red" && to.state === "fixing") return "REVISE on red CI, CI fix";
  if (action === "T3Revise" && to.state === "fixing") return "REVISE, under the round cap";
  if (action === "T3Revise") return "REVISE at the cap";
  if (action === "T3Continue") return "REVISE at the cap, still converging, one more round";
  if (action === "T3Stalled") return "REVISE with a second flat round, stalled";
  if (action === "T3Repeat") return "REVISE repeats a blocking finding, the fix waits for Max";
  if (action === "T3Unsat") return "REVISE with unsat=, the criterion goes to Max";
  if (action === "T7Blocked") return "BLOCKED";
  if (action === "T4Approve") return "APPROVE on the current head";
  if (action === "T4ApproveQaFail" && to.state === "fixing") return "APPROVE with QA FAIL, fix round";
  if (action === "T4ApproveQaFail") return "APPROVE with QA FAIL at the cap";
  if (action === "T4ApproveCiRed") return "APPROVE on red CI, CI fix";
  if (action === "T3ReviseCiRedStuck" || action === "T4ApproveCiRedStuck") return "3rd red CI at a verdict";
  if (action === "T4HeadMoves") return "a new head is pushed";
  if (action === "T4PatchDiffers") return "head changed and the patch differs";
  if (action === "T4ShipMerge") return "ship = merge, QA covers the head";
  if (action === "T4ShipHandoff") return "ship = handoff, QA covers the head";
  if (action === "T4ShipAfter") return "ship = after an approver, QA covers the head";
  if (action === "T4Hold" && from.qa.visual) return "QA PASS with visual evidence, held for an approver's OK";
  if (action === "T4Hold") return "ship = merge or handoff and the PR is held, QA covers the head";
  if (action === "T4HoldOk") return "approver's OK at the head";
  if (action === "T4HoldUnlabel") return "approver removes a label-only hold";
  if (action === "T4HoldOkQueue") return "approver's OK at the head, finish_line merge";
  if (action === "T4HoldOkHandoff") return "approver's OK at the head, ship = handoff, finish_line ready-for-review";
  if (action === "T4HoldPatchDiffers") return "head changed and the patch differs";
  if (action === "T4HoldBaseUpdate") return "PR dirty or behind, base update";
  if (action === "T8Ok") return "OK names the previewed SHA";
  if (action === "T8Decline") return "declined";
  if (action === "T8DeclineStuck") return "3rd decline";
  if (action === "T9PostMerge") return "project has a post-merge check";
  if (action === "MergedDone") return "merged";
  if (action === "T9Pass") return "post-merge passes";
  if (action === "T9Fail") return "post-merge fails, follow-up filed";
  if (action === "MaxOkAnotherRound") return "Max okays one more round";
  if (action === "MaxOkAfterHandoff") return "approver's go at the cap, one more round";
  if (action === "MaxGoAfterBlocked") return "approver's go, fresh review at the same round";
  if (action === "ApproverOverrule" && from.state === "waiting-max") {
    return "approver's go names Overrule the finding at a repeat stop, review at the same round";
  }
  if (action === "ApproverOverrule") return "approver's go names Overrule the finding, review at the same round";
  if (action === "RepeatAnotherRound") return "approver's go at a repeat stop, the paused fix resumes";
  if (action === "EngineCapGrant") return "rule engine grants one more round at the cap";
  if (action === "EngineCapEscalate") return "rule engine escalates the cap stop to Max";
  if (action === "EngineRepeatGrant") return "rule engine grants one more round at a repeat stop";
  if (action === "EngineRepeatEscalate") return "rule engine escalates the repeat stop to Max";
  if (action === "T1UnsatFix") return "approver's building go on an unsat= REVISE, fix round";
  if (action === "ReenterAfterHandoff") return "trusted ready at a new head, within the effective cap";
  if (action === "ReopenAfterHandoff") return "approver's building go within the cap, reopen";
  // A merge seen in any state ends the ticket (#108); the chart draws only the
  // handed-off one, and section 4.1 says the rest in prose. From merge-queue
  // the QueueMerge arrow's label names it.
  if (action === "MergeObserved") return from.state === "handed-off" ? "PR merged" : null;
  if (action === "T4ShipQueue") return "APPROVE, finish_line merge, QA covers the head";
  if (action === "QueueMerge") {
    return "poller squash-merges the queue head (clean, CI green, approval covers the head), or the merge is observed";
  }
  if (action === "QueueConflict" && from.state === "waiting-external") {
    return "PR waiting on an approver conflicts with base, update-from-main queued";
  }
  if (action === "QueueConflict") return "PR conflicts with base, update-from-main queued";
  if (action === "QueueClosed") return "PR closed unmerged";
  if (action === "QueueGoPlan" && from.state === "updating") return "trusted kind=go during an update, queue plan";
  if (action === "QueueGoBuild" && from.state === "updating") return "trusted kind=go during an update, queue build";
  if (action === "QueueGoPlan") return "trusted kind=go, queue plan";
  if (action === "QueueGoBuild") return "trusted kind=go, queue build";
  if (action === "UpdateTrivial" && to.state === "waiting-external") {
    return "trivial update, approval carried, back to waiting on an approver";
  }
  if (action === "UpdateTrivial") return "trivial update, approval carried";
  if (action === "UpdateNonTrivial") return "non-trivial update, cross-family re-review";
  if (action === "UpdateCiRed") return "update's ready on red CI, CI fix";
  if (action === "UpdateCiRedStuck") return "3rd red CI on an update";
  if (action === "UpdateAsk") return "the update job asks a question";
  if (action === "UpdateFailed") return "update fails once, back to the queue state";
  if (action === "UpdateStuck") return "two failed updates (update-failed-2)";
  if (action === "UpdateRetry") return "retry on update-failed-2, one failure counted";
  if (action === "RebaseReturn" && to.state === "capped") return "rebase done, back to capped";
  if (action === "RebaseReturn") return "rebase changed nothing or retarget carried, approval restored";
  if (action === "RebaseQueued") return "trusted kind=rebase, rebase-only fix";
  if (action === "RebaseReady") return "ready, CI green";
  if (action === "StackRetarget") return "parent merged, retarget rebase, one scoped review";
  if (action === "StackHold") return "parent closed unmerged or the retarget fails, needs attention";
  if (action === "LinearHandoff") return "Max moves the Linear issue to a handoff state";
  if (action === "LinearResume") return "Linear back to a started state, the prior state resumes";
  // Linear Done or Canceled settles any ticket past go (#749); the chart draws
  // only the handed-off-externally ones, and section 4.1 says the rest in prose.
  if (from.state !== "handed-off-externally" && (action === "LinearDone" || action === "LinearCanceled")) {
    return null;
  }
  if (action === "LinearDone" && to.state === "merged") return "Linear Done, PR merged";
  if (action === "LinearDone") return "Linear Done, PR not merged";
  if (action === "LinearCanceled") return "Linear Canceled";
  if (action === "QaEnvFailPark") return "QA environment fails twice at one head";
  if (action === "QaBlockedPark") return "QA blocked twice at one head";
  if (action === "QaDriftPark") return "QA drift FAIL";
  if (action === "QaParkAnswered") return "answer, QA runs again at the same head";
  return action;
};
