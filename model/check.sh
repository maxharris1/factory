#!/bin/sh
# /statechart check for the section 4 ticket loop.
# Phase 1 and the T9-enabled model must pass TLC. The drawing configs must
# match the section 4.1 state names.
# "safety" runs steps 1-20, "liveness" runs 21-23, and omitting the argument runs all.
set -eu

usage() {
  echo "usage: $0 [--check] [safety|liveness]" >&2
  exit 2
}

check_mode=0
part=all
for arg do
  case $arg in
    --check)
      [ "$check_mode" -eq 0 ] || usage
      check_mode=1
      ;;
    safety | liveness)
      [ "$part" = all ] || usage
      part=$arg
      ;;
    *) usage ;;
  esac
done

root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
spec=$root/model/Orchestrator.tla
view=$root/model/view.mjs
pin=c742dd61706fbacc1b95f1a20b7b988cf096ce6c
jar_sha=936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88

# GitHub sometimes answers 429 or 5xx. Try each download a few times.
retry() {
  tries=1
  until "$@"; do
    [ "$tries" -lt 5 ] || return 1
    sleep $((tries * 15))
    tries=$((tries + 1))
  done
}

if [ -z "${TLA2TOOLS:-}" ]; then
  dest=${XDG_CACHE_HOME:-$HOME/.cache}/factory-tlc/tla2tools-1.7.4.jar
  mkdir -p "$(dirname "$dest")"
  if [ ! -f "$dest" ] || ! echo "$jar_sha  $dest" | sha256sum -c - >/dev/null 2>&1; then
    tmp=$(mktemp)
    retry curl -fsSL -o "$tmp" "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar"
    echo "$jar_sha  $tmp" | sha256sum -c -
    mv "$tmp" "$dest"
  fi
  TLA2TOOLS=$dest
  export TLA2TOOLS
fi

if [ -z "${STATECHART:-}" ]; then
  vendored=$root/skills/pstack/skills/statechart/scripts/statechart
  bundled=$HOME/.cursor/plugins/cache/cursor-public/9717366/$pin/skills/statechart/scripts/statechart
  if [ -z "${STATECHART_NO_VENDORED:-}" ] && [ -f "$vendored" ]; then
    STATECHART=$vendored
  elif [ -f "$bundled" ]; then
    STATECHART=$bundled
  else
    cache=${XDG_CACHE_HOME:-$HOME/.cache}/factory-statechart/$pin
    STATECHART=$cache/pstack/skills/statechart/scripts/statechart
    if [ ! -f "$STATECHART" ]; then
      rm -rf "$cache"
      mkdir -p "$cache"
      git -C "$cache" init -q
      git -C "$cache" remote add origin https://github.com/cursor/plugins.git
      git -C "$cache" sparse-checkout init --cone
      git -C "$cache" sparse-checkout set pstack/skills/statechart
      retry git -C "$cache" fetch --depth 1 origin "$pin"
      git -C "$cache" checkout -q --detach FETCH_HEAD
    fi
  fi
  export STATECHART
fi

if [ ! -f "$STATECHART" ]; then
  echo "statechart launcher not found at $STATECHART" >&2
  exit 1
fi

section41="abandoned
awaiting-ok
blocked
building
capped
done
fixing
handed-off
handed-off-externally
intake
merge-queue
merged
plan-check
planning
post-merge
questions
refused
review
ship
stuck
updating
waiting-external
waiting-max"

phase1_states=$(printf '%s\n' "$section41" | grep -vx 'post-merge')

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

state_labels() {
  sed -n 's/^  s[0-9][0-9]*: //p' "$1" | sort
}

# statechart drops a step that stays on one label. Section 4.1 still has
# Building --> Building and Fixing --> Fixing for CI red. Put those arrows on
# the drawing. The injected loops are checked against section 4.1, not the
# model.
add_ci_red_self_loops() {
  awk '
    $1 ~ /^s[0-9]+:$/ && ($2 == "building" || $2 == "fixing") {
      id = $1
      sub(/:$/, "", id)
      ids[++n] = id
    }
    $2 == "-->" && $3 == $1 ":" { has[$1] = 1 }
    /^  class s/ && !inserted {
      for (i = 1; i <= n; i++) {
        if (!has[ids[i]]) print "  " ids[i] " --> " ids[i] ": CI red, fix"
      }
      inserted = 1
    }
    { print }
  ' "$1"
}

# The state the shortest path under "## <rule> breaks" ends in.
break_end() {
  awk -v head="## $1 breaks" '
    $0 == head { on = 1; next }
    on && /^## / { exit }
    on && /^[0-9]+\. / { last = $0 }
    END {
      n = split(last, parts, ": ")
      sub(/^[0-9]+\. /, "", parts[n])
      print parts[n]
    }
  ' "$2"
}

break_has_state() {
  awk -v head="## $1 breaks" -v state="$2" '
    $0 == head { on = 1; next }
    on && /^## / { exit }
    on && /^[0-9]+\. / {
      n = split($0, parts, ": ")
      sub(/^[0-9]+\. /, "", parts[n])
      if (parts[n] == state || index(parts[n], state ", ") == 1) found = 1
    }
    END { exit(found ? 0 : 1) }
  ' "$3"
}

expect_break() {
  name=$1
  rule=$2
  end=$3
  grep -q "^## $rule breaks\$" "$RUN_OUT/report.md" || fail "$name did not break $rule"
  [ "$(break_end "$rule" "$RUN_OUT/report.md")" = "$end" ] ||
    fail "$name counterexample did not end in $end"
}

# Logs stay outside --out. statechart refuses a folder that is not empty.
run_statechart() {
  cfg=$1
  RUN_OUT=$(mktemp -d)
  RUN_LOG=$(mktemp)
  RUN_ERR=$(mktemp)
  set +e
  "$STATECHART" "${2:-$spec}" --config "$cfg" --view "${3:-$view}" --out "$RUN_OUT" >"$RUN_LOG" 2>"$RUN_ERR"
  RUN_CODE=$?
  set -e
}

show_run() {
  echo "--- stdout ---" >&2
  cat "$RUN_LOG" >&2
  echo "--- stderr ---" >&2
  cat "$RUN_ERR" >&2
}

expect_clean() {
  name=$1
  expected=$2
  if [ "$RUN_CODE" -ne "$expected" ]; then
    show_run
    fail "$name exited $RUN_CODE, expected $expected"
  fi
  if [ -s "$RUN_ERR" ]; then
    show_run
    fail "$name wrote to stderr"
  fi
}

_safety_step_1() {
  echo "1/23 phase 1 model (T9 off)"
  run_statechart "$root/model/Orchestrator.cfg"
  expect_clean "phase 1" 0
  grep -q '^## Rules that hold$' "$RUN_OUT/report.md" || fail "phase 1 report has no holding rules"
  grep -q 'T1KindGo' "$RUN_OUT/report.md" || fail "phase 1 report did not check T1KindGo"
  grep -q 'T1PDecided' "$RUN_OUT/report.md" || fail "phase 1 report did not check T1PDecided"
  grep -q 'Phase1T9Off' "$RUN_OUT/report.md" || fail "phase 1 report did not check Phase1T9Off"
  grep -q 'HandoffCountsApprovedRound' "$RUN_OUT/report.md" || fail "phase 1 report did not check HandoffCountsApprovedRound"
  grep -q 'ReopenHoldOnlyAtWork' "$RUN_OUT/report.md" || fail "phase 1 report did not check ReopenHoldOnlyAtWork"
  grep -q 'ShipNeedsCoveredQa' "$RUN_OUT/report.md" || fail "phase 1 report did not check ShipNeedsCoveredQa"
  grep -q 'QaResultFromRun' "$RUN_OUT/report.md" || fail "phase 1 report did not check QaResultFromRun"
  grep -q 'QaRunsInReview' "$RUN_OUT/report.md" || fail "phase 1 report did not check QaRunsInReview"
  grep -q 'VisualHoldNeedsOk' "$RUN_OUT/report.md" || fail "phase 1 report did not check VisualHoldNeedsOk"
  grep -q 'RebaseDecided' "$RUN_OUT/report.md" || fail "phase 1 report did not check RebaseDecided"
  grep -q 'RebaseReturns' "$RUN_OUT/report.md" || fail "phase 1 report did not check RebaseReturns"
  grep -q 'UpdateDecided' "$RUN_OUT/report.md" || fail "phase 1 report did not check UpdateDecided"
  grep -q 'RepeatDecided' "$RUN_OUT/report.md" || fail "phase 1 report did not check RepeatDecided"
  grep -q 'RebaseSpendsNoRound' "$RUN_OUT/report.md" || fail "phase 1 report did not check RebaseSpendsNoRound"
  grep -q 'UpdateSpendsNoRound' "$RUN_OUT/report.md" || fail "phase 1 report did not check UpdateSpendsNoRound"
  grep -q 'RebaseKeepsExtra' "$RUN_OUT/report.md" || fail "phase 1 report did not check RebaseKeepsExtra"
  grep -q 'RebaseReviewsAtR' "$RUN_OUT/report.md" || fail "phase 1 report did not check RebaseReviewsAtR"
  grep -q 'RepeatCountsStoppedRound' "$RUN_OUT/report.md" || fail "phase 1 report did not check RepeatCountsStoppedRound"
  for rule in NoShipIntoParent StackHeldStartsNoJob StackDecided StackSpendsNoRound; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "phase 1 report did not check $rule"
  done
  for rule in ConvergenceDecided StalledStops ContinueNeverCaps; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "phase 1 report did not check $rule"
  done
  for rule in CiAtReviewedHead ReadyRecordsGreen ParkKeepsCi ShipNeedsGreenCi PendingReviewNeedsKey StartBeforeCiDecided ResumeKeepsCi GrantKeepsGate RedCountedOnce; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "phase 1 report did not check $rule"
  done
  for rule in EngineDecided EngineEscalatesConvergence EngineScopedToStops; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "phase 1 report did not check $rule"
  done
  if grep -q ' breaks$' "$RUN_OUT/report.md"; then
    fail "phase 1 report contains a broken rule"
  fi
}

_safety_step_2() {
  echo "2/23 model with T9 enabled"
  run_statechart "$root/model/OrchestratorAll.cfg"
  expect_clean "T9-enabled" 0
  grep -q 'T9Decided' "$RUN_OUT/report.md" || fail "T9-enabled report did not check T9Decided"
  grep -q 'RebaseDecided' "$RUN_OUT/report.md" || fail "T9-enabled report did not check RebaseDecided"
  grep -q 'RebaseReturns' "$RUN_OUT/report.md" || fail "T9-enabled report did not check RebaseReturns"
  grep -q 'UpdateDecided' "$RUN_OUT/report.md" || fail "T9-enabled report did not check UpdateDecided"
  grep -q 'RepeatDecided' "$RUN_OUT/report.md" || fail "T9-enabled report did not check RepeatDecided"
  grep -q 'RebaseSpendsNoRound' "$RUN_OUT/report.md" || fail "T9-enabled report did not check RebaseSpendsNoRound"
  grep -q 'UpdateSpendsNoRound' "$RUN_OUT/report.md" || fail "T9-enabled report did not check UpdateSpendsNoRound"
  grep -q 'RebaseKeepsExtra' "$RUN_OUT/report.md" || fail "T9-enabled report did not check RebaseKeepsExtra"
  grep -q 'RebaseReviewsAtR' "$RUN_OUT/report.md" || fail "T9-enabled report did not check RebaseReviewsAtR"
  grep -q 'RepeatCountsStoppedRound' "$RUN_OUT/report.md" || fail "T9-enabled report did not check RepeatCountsStoppedRound"
  grep -q 'QaRunsInReview' "$RUN_OUT/report.md" || fail "T9-enabled report did not check QaRunsInReview"
  grep -q 'VisualHoldNeedsOk' "$RUN_OUT/report.md" || fail "T9-enabled report did not check VisualHoldNeedsOk"
  for rule in NoShipIntoParent StackHeldStartsNoJob StackDecided StackSpendsNoRound; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "T9-enabled report did not check $rule"
  done
  for rule in ConvergenceDecided StalledStops ContinueNeverCaps; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "T9-enabled report did not check $rule"
  done
  for rule in CiAtReviewedHead ReadyRecordsGreen ParkKeepsCi ShipNeedsGreenCi PendingReviewNeedsKey StartBeforeCiDecided ResumeKeepsCi GrantKeepsGate RedCountedOnce; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "T9-enabled report did not check $rule"
  done
  for rule in EngineDecided EngineEscalatesConvergence EngineScopedToStops; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "T9-enabled report did not check $rule"
  done
  if grep -q ' breaks$' "$RUN_OUT/report.md"; then
    fail "T9-enabled report contains a broken rule"
  fi
}

_safety_steps_3_to_16() {
  echo "3/23 phase 1 chart"
  run_statechart "$root/model/chart.cfg"
  expect_clean "phase 1 chart" 0
  got=$(state_labels "$RUN_OUT/chart.mmd")
  want=$(printf '%s\n' "$phase1_states" | sort)
  [ "$got" = "$want" ] || fail "phase 1 chart states are not section 4.1 without post-merge"
  if state_labels "$RUN_OUT/chart.mmd" | grep -qx 'post-merge'; then
    fail "phase 1 chart reached post-merge"
  fi
  grep -q 'kind=go' "$RUN_OUT/chart.mmd" || fail "phase 1 chart has no kind=go handoff"

  echo "4/23 section 4.1 chart"
  run_statechart "$root/model/chart-all.cfg"
  expect_clean "section 4.1 chart" 0
  got=$(state_labels "$RUN_OUT/chart.mmd")
  want=$(printf '%s\n' "$section41" | sort)
  [ "$got" = "$want" ] || fail "section 4.1 chart states do not match"
  grep -q 'kind=go, queue build' "$RUN_OUT/chart.mmd" || fail "chart is missing kind=go build"
  grep -q 'kind=go, queue plan' "$RUN_OUT/chart.mmd" || fail "chart is missing kind=go plan"
  grep -q 'trusted builder posts kind=plan' "$RUN_OUT/chart.mmd" || fail "chart is missing kind=plan"
  grep -q 'project has a post-merge check' "$RUN_OUT/chart.mmd" || fail "chart is missing T9"
  grep -q 'Max hands it off' "$RUN_OUT/chart.mmd" || fail "chart is missing Max's hand-off"
  grep -q 'plan over the size line with a split, file the parts' "$RUN_OUT/chart.mmd" || fail "chart is missing the plan auto-split"
  grep -q 'trusted kind=rebase, rebase-only fix' "$RUN_OUT/chart.mmd" || fail "chart is missing kind=rebase"
  grep -q 'parent merged, retarget rebase, one scoped review' "$RUN_OUT/chart.mmd" || fail "chart is missing the stacked retarget review"
  grep -q 'REVISE repeats a blocking finding, the fix waits for Max' "$RUN_OUT/chart.mmd" || fail "chart is missing the repeat stop"
  grep -q "approver's go at a repeat stop, the paused fix resumes" "$RUN_OUT/chart.mmd" || fail "chart is missing the repeat stop's release"
  grep -q "approver's go names Overrule the finding at a repeat stop" "$RUN_OUT/chart.mmd" || fail "chart is missing the repeat stop's Overrule"
  grep -q 'REVISE at the cap, still converging, one more round' "$RUN_OUT/chart.mmd" || fail "chart is missing Continue"
  grep -q 'REVISE with a second flat round, stalled' "$RUN_OUT/chart.mmd" || fail "chart is missing Stalled"
  grep -q 'ready, CI pending, start_before_ci' "$RUN_OUT/chart.mmd" || fail "chart is missing the pending-CI ready"
  grep -q 'REVISE on red CI, CI fix' "$RUN_OUT/chart.mmd" || fail "chart is missing the red-CI REVISE"
  grep -q '3rd red CI at a verdict' "$RUN_OUT/chart.mmd" || fail "chart is missing the 3rd red CI at a verdict"
  grep -q 'APPROVE with QA FAIL, fix round' "$RUN_OUT/chart.mmd" || fail "chart is missing the QA FAIL fix round"
  grep -q 'APPROVE with QA FAIL at the cap' "$RUN_OUT/chart.mmd" || fail "chart is missing the QA FAIL cap"
  grep -q 'QA drift FAIL' "$RUN_OUT/chart.mmd" || fail "chart is missing the QA drift park"
  grep -q "QA PASS with visual evidence, held for an approver's OK" "$RUN_OUT/chart.mmd" || fail "chart is missing the visual QA hold"
  grep -q 'PR waiting on an approver conflicts with base' "$RUN_OUT/chart.mmd" || fail "chart is missing the waiting-external update"
  grep -q 'trivial update, approval carried, back to waiting on an approver' "$RUN_OUT/chart.mmd" || fail "chart is missing the update's return to waiting-external"
  grep -q "update's ready on red CI, CI fix" "$RUN_OUT/chart.mmd" || fail "chart is missing the update CI fix"
  grep -q 'trusted kind=go during an update, queue plan' "$RUN_OUT/chart.mmd" || fail "chart is missing the update go to planning"
  grep -q 'trusted kind=go during an update, queue build' "$RUN_OUT/chart.mmd" || fail "chart is missing the update go to building"
  grep -q 'the update job asks a question' "$RUN_OUT/chart.mmd" || fail "chart is missing the update question"
  grep -q 'answer, the update resumes' "$RUN_OUT/chart.mmd" || fail "chart is missing the update resume"
  edges=$(awk '
    $1 ~ /^s[0-9]+:$/ { names[$1] = $2 }
    $2 == "-->" { $1 = names[$1 ":"]; $3 = names[$3]; print }
  ' "$RUN_OUT/chart.mmd")
  for target in awaiting-ok handed-off merge-queue waiting-external; do
    echo "$edges" | grep -q "^fixing --> $target rebase changed nothing or retarget carried, approval restored" ||
      fail "chart is missing the rebase return to $target"
  done
  echo "$edges" | grep -q '^fixing --> capped rebase done, back to capped' || fail "chart is missing the rebase return to capped"
  if echo "$edges" | grep -q '^stuck --> updating '; then
    fail "chart draws the stuck update retry"
  fi
  drawn=$(mktemp)
  add_ci_red_self_loops "$RUN_OUT/chart.mmd" >"$drawn"
  diff -u "$root/model/chart.mmd" "$drawn" || fail "model/chart.mmd is not the section 4.1 chart"

  echo "5/23 fixture omitting T1"
  run_statechart "$root/model/fixtures/omit-t1.cfg"
  expect_clean "omit-t1" 1
  expect_break "omit-t1" T1KindGo questions

  echo "6/23 fixture omitting T1P"
  run_statechart "$root/model/fixtures/omit-t1p.cfg"
  expect_clean "omit-t1p" 1
  expect_break "omit-t1p" T1PDecided planning

  echo "7/23 fixture dropping the covered guard on ship = merge"
  run_statechart "$root/model/fixtures/omit-ship-guard.cfg"
  expect_clean "omit-ship-guard" 1
  expect_break "omit-ship-guard" ShipPinnedToCoveredHead merged

  echo "8/23 fixture dropping the QA guard on APPROVE"
  run_statechart "$root/model/fixtures/omit-qa-guard.cfg"
  expect_clean "omit-qa-guard" 1
  expect_break "omit-qa-guard" ShipNeedsCoveredQa merged

  echo "9/23 fixture dropping the visual guard on ship = merge"
  run_statechart "$root/model/fixtures/omit-visual-guard.cfg"
  expect_clean "omit-visual-guard" 1
  expect_break "omit-visual-guard" VisualHoldNeedsOk merged

  echo "10/23 fixture omitting TRB"
  run_statechart "$root/model/fixtures/omit-trb.cfg"
  expect_clean "omit-trb" 1
  expect_break "omit-trb" RebaseDecided review

  echo "11/23 fixture dropping the stacked guard on ship = merge"
  run_statechart "$root/model/fixtures/omit-stack-guard.cfg"
  expect_clean "omit-stack-guard" 1
  expect_break "omit-stack-guard" NoShipIntoParent merged

  echo "12/23 fixture letting a held stacked child start a job"
  run_statechart "$root/model/fixtures/omit-hold-guard.cfg"
  expect_clean "omit-hold-guard" 1
  expect_break "omit-hold-guard" StackHeldStartsNoJob ship

  echo "13/23 fixture omitting TST"
  run_statechart "$root/model/fixtures/omit-tst.cfg"
  expect_clean "omit-tst" 1
  expect_break "omit-tst" StackDecided ship

  echo "14/23 fixture letting the scoped review spend a round"
  run_statechart "$root/model/fixtures/omit-stack-round.cfg"
  expect_clean "omit-stack-round" 1
  expect_break "omit-stack-round" StackSpendsNoRound review

  echo "15/23 fixture dropping the stall on a second flat round"
  run_statechart "$root/model/fixtures/omit-stall.cfg"
  expect_clean "omit-stall" 1
  expect_break "omit-stall" StalledStops fixing

  echo "16/23 fixture omitting TU"
  run_statechart "$root/model/fixtures/omit-tu.cfg"
  expect_clean "omit-tu" 1
  expect_break "omit-tu" UpdateDecided updating
}

_safety_step_17() {
  echo "17/23 convergence against the REVISEs of earlier rounds"
  run_statechart "$root/model/Convergence.cfg" "$root/model/Convergence.tla"
  expect_clean "convergence probe" 0
  for rule in EarlierRevises RebaseReviewGetsNoRound; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "convergence probe did not check $rule"
  done
  if grep -q ' breaks$' "$RUN_OUT/report.md"; then
    fail "convergence probe report contains a broken rule"
  fi
}

_safety_steps_18_to_20() {
  echo "18/23 fixture dropping the CI guard on APPROVE"
  run_statechart "$root/model/fixtures/omit-ci-guard.cfg"
  expect_clean "omit-ci-guard" 1
  expect_break "omit-ci-guard" ShipNeedsGreenCi ship

  echo "19/23 CI and the red gate across same-head resumes and round grants"
  run_statechart "$root/model/CiResume.cfg" "$root/model/CiResume.tla"
  expect_clean "CI resume probe" 0
  for rule in ShipOnlyOnGreenHead GateCountsRedHeads ThirdRedStops; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "CI resume probe did not check $rule"
  done
  if grep -q ' breaks$' "$RUN_OUT/report.md"; then
    fail "CI resume probe report contains a broken rule"
  fi

  echo "20/23 model transitions export"
  if [ "$check_mode" -eq 1 ]; then
    python3 -I "$root/model/export_transitions.py" --check --tla2tools "$TLA2TOOLS"
  else
    python3 -I "$root/model/export_transitions.py" --tla2tools "$TLA2TOOLS"
  fi
}

# Each TLC invocation runs with -workers 1; fan out the four independent
# safety lanes across the 4 runner vCPUs and replay output in 1..20 order.
check_safety() {
  safety_dir=$(mktemp -d)
  ( _safety_step_1 ) >"$safety_dir/1.out" 2>"$safety_dir/1.err" &
  p1=$!
  ( _safety_step_2 ) >"$safety_dir/2.out" 2>"$safety_dir/2.err" &
  p2=$!
  ( _safety_step_17 ) >"$safety_dir/17.out" 2>"$safety_dir/17.err" &
  p3=$!
  (
    _safety_steps_3_to_16 >"$safety_dir/3_16.out" 2>"$safety_dir/3_16.err" &&
      _safety_steps_18_to_20 >"$safety_dir/18_20.out" 2>"$safety_dir/18_20.err"
  ) &
  p4=$!

  rc=0
  wait "$p1" || rc=1
  wait "$p2" || rc=1
  wait "$p3" || rc=1
  wait "$p4" || rc=1

  for seg in 1 2 3_16 17 18_20; do
    if [ -f "$safety_dir/$seg.out" ]; then
      cat "$safety_dir/$seg.out"
    fi
    if [ -f "$safety_dir/$seg.err" ]; then
      cat "$safety_dir/$seg.err" >&2
    fi
  done
  rm -rf "$safety_dir"
  if [ "$rc" -ne 0 ]; then
    exit "$rc"
  fi
}

check_liveness() {
  echo "21/23 liveness under weak fairness"
  run_statechart "$root/model/OrchestratorLiveness.cfg"
  expect_clean liveness 0
  for rule in NoSilentStall WaitingHasEscape; do
    grep -q "$rule" "$RUN_OUT/report.md" || fail "liveness report did not check $rule"
  done
  if grep -q '^## Rules not checked$' "$RUN_OUT/report.md"; then
    fail "liveness report has rules not checked"
  fi
  if grep -q ' breaks$' "$RUN_OUT/report.md"; then
    fail "liveness report contains a broken rule"
  fi

  # A lasso has no single end state, so only the break itself is checked.
  echo "22/23 fixture with no fairness"
  run_statechart "$root/model/fixtures/no-fairness.cfg"
  expect_clean no-fairness 1
  grep -q '^## NoSilentStall breaks$' "$RUN_OUT/report.md" || fail "no-fairness did not break NoSilentStall"

  echo "23/23 fixture waiting on an external approver"
  run_statechart "$root/model/fixtures/external-wait.cfg" "$spec" "$root/model/fixtures/external-wait.mjs"
  expect_clean external-wait 1
  grep -q '^## ExternalWaitEnds breaks$' "$RUN_OUT/report.md" || fail "external-wait did not break ExternalWaitEnds"
  break_has_state ExternalWaitEnds waiting-external "$RUN_OUT/report.md" ||
    fail "external-wait counterexample has no external wait"
}

if [ "$part" != liveness ]; then
  check_safety
fi
if [ "$part" != safety ]; then
  check_liveness
fi
echo "statechart ok"
