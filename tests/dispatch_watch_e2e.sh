#!/usr/bin/env bash
# dispatch_watch.py E2E — does not touch live topics/state.
# Creates a throwaway topic (orchestration.dispatch.e2e.<pid>), produces synthetic
# events, and checks only the verdict logic with a temp state dir.
# Scenarios: normal dispatch (pointer advances, no re-alert) / un-dispatched (re-wake) /
# failure flag / test-prefix skip.
set -uo pipefail
# Use one broker for the health gate and this script (#19): inherit RPK_BROKERS if set,
# else default. The parent runner exports the same default before its health check.
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="$ROOT/scripts"
TMP="$(mktemp -d)"
TOPIC="orchestration.dispatch.e2e.$$"
trap 'rm -rf "$TMP"; rpk topic delete "$TOPIC" >/dev/null 2>&1 || true' EXIT

pass=0; fail=0
check() { if [[ "$2" == "$3" ]]; then echo "PASS | $1 | expected=$2 actual=$3"; pass=$((pass+1));
  else echo "FAIL | $1 | expected=$2 actual=$3"; fail=$((fail+1)); fi; }

produce() { printf '%s' "$1" | rpk topic produce "$TOPIC" -k "$2" -f '%v' >/dev/null 2>&1; }

rpk topic create "$TOPIC" -p 3 >/dev/null 2>&1 || { echo "topic create failed (broker up?)"; exit 1; }

# Synthetic events: one real request (req-AAA) + one test-prefix (e2e-x).
# Fail fast if either produce fails so the exclusion assertion cannot pass on an
# incomplete setup (#17).
if ! produce '{"task_id":"req-AAA","lane":"ops","title":"realA","state":"queued"}' "req-AAA"; then
  echo "FAIL | fixture produce req-AAA failed"; exit 1
fi
if ! produce '{"task_id":"e2e-x","lane":"ops","title":"testonly","state":"queued"}' "e2e-x"; then
  echo "FAIL | fixture produce e2e-x failed"; exit 1
fi

# Baseline timing/dry-run values are set explicitly before "$@" so a caller's exported
# values (e.g. DISPATCH_REWAKE_SECS=0) cannot change the default scenarios (#18).
# Scenario-specific overrides are appended after the baseline and win.
run() { # state_dir dispatched_file [env...]
  local sd="$1" df="$2"; shift 2
  env KEYRING_BUS_ROOT="$ROOT" KEYRING_HOOK_STATE="$sd" DISPATCH_DISPATCHED_FILE="$df" \
    DISPATCH_TOPIC="$TOPIC" \
    DISPATCH_REWAKE_SECS=120 DISPATCH_FAILURE_GRACE_SECS=300 DISPATCH_FAILURE_REWAKE_SECS=900 \
    KEYRING_HOOK_DRY_RUN=0 "$@" python3 "$BIN/dispatch_watch.py"
}

# --- A: un-dispatched state → wake, real request included / test prefix excluded ---
mkdir -p "$TMP/sA"; : > "$TMP/dA.jsonl"
OUT_A=$(run "$TMP/sA" "$TMP/dA.jsonl")
A_DEC=$(printf '%s' "$OUT_A" | jq -r .decision)
A_HASREAL=$(printf '%s' "$OUT_A" | jq -r '[.payload.dispatch_events[]?.value.task_id]|index("req-AAA")!=null')
A_NOTEST=$(printf '%s' "$OUT_A" | jq -r '[.payload.dispatch_events[]?.value.task_id]|index("e2e-x")==null')
# The partition+offset req-AAA landed on (key-hashed, so not fixed) — needed for the pointer check in C.
A_PART=$(printf '%s' "$OUT_A" | jq -r '[.payload.dispatch_events[]? | select(.value.task_id=="req-AAA") | .partition][0]')
A_OFF=$(printf '%s' "$OUT_A" | jq -r '[.payload.dispatch_events[]? | select(.value.task_id=="req-AAA") | .offset][0]')
A_NEXT=$(( A_OFF + 1 ))
check "A un-dispatched→wake" "wake" "$A_DEC"
check "A real request included" "true" "$A_HASREAL"
check "A test prefix excluded" "true" "$A_NOTEST"

# --- B: immediate re-run (within re-alert interval) → silent ---
OUT_B=$(run "$TMP/sA" "$TMP/dA.jsonl")
check "B within re-alert interval→silent" "silent" "$(printf '%s' "$OUT_B" | jq -r .decision)"

# --- C: real request dispatched → pointer advances, no re-alert ---
echo '{"task_id":"req-AAA","chat_id":"x","verified":true}' >> "$TMP/dA.jsonl"
OUT_C=$(run "$TMP/sA" "$TMP/dA.jsonl" DISPATCH_REWAKE_SECS=0)
check "C after dispatch→silent" "silent" "$(printf '%s' "$OUT_C" | jq -r .decision)"
# Pointer must advance past req-AAA's offset (>= offset+1). It may go further if a test
# record hashed onto the same partition and was also consumed.
C_PTR=$(jq -r --arg p "$A_PART" '.[$p] // 0' "$TMP/sA/orchestrator_dispatch.processed.json")
if [[ "$C_PTR" -ge "$A_NEXT" ]]; then C_ADV=true; else C_ADV=false; fi
check "C pointer advanced past p$A_PART offset $A_OFF (≥$A_NEXT, got $C_PTR)" "true" "$C_ADV"
# Pending set should no longer contain req-AAA after it is dispatched.
C_PEND=$(jq -r '[.[]?.value.task_id]|index("req-AAA")!=null' "$TMP/sA/orchestrator_dispatch.pending.json" 2>/dev/null || echo false)
check "C pending cleared of req-AAA" "false" "$C_PEND"

# --- D: not dispatched past grace → 'dispatch failure' flag ---
mkdir -p "$TMP/sD"; : > "$TMP/dD.jsonl"
run "$TMP/sD" "$TMP/dD.jsonl" >/dev/null   # first pass: wake + first_seen
# pending.json now holds req-AAA; age it past the grace window.
jq 'map(if .value.task_id=="req-AAA" then .first_seen = (now-1000) else . end)' \
  "$TMP/sD/orchestrator_dispatch.pending.json" > "$TMP/p.json" \
  && mv "$TMP/p.json" "$TMP/sD/orchestrator_dispatch.pending.json"
OUT_D=$(run "$TMP/sD" "$TMP/dD.jsonl" DISPATCH_FAILURE_GRACE_SECS=0 DISPATCH_REWAKE_SECS=0)
D_FAIL=$(printf '%s' "$OUT_D" | jq -r '[.payload.dispatch_failures[]?.task_id]|index("req-AAA")!=null')
check "D past grace→failure flag" "true" "$D_FAIL"
echo "   D reason=$(printf '%s' "$OUT_D" | jq -r .reason)"

# --- E: a stuck task does not hide a later one (#9) ---
# req-AAA (unrecorded) stays pending, but a NEW task produced afterwards must still be read
# and surfaced — the read position advances independently of the blocked processed pointer.
mkdir -p "$TMP/sE"; : > "$TMP/dE.jsonl"
run "$TMP/sE" "$TMP/dE.jsonl" >/dev/null   # first pass: req-AAA + e2e-x seen, req-AAA pending
if ! produce '{"task_id":"req-BBB","lane":"ops","title":"later","state":"queued"}' "req-BBB"; then
  echo "FAIL | fixture produce req-BBB failed"; exit 1
fi
OUT_E=$(run "$TMP/sE" "$TMP/dE.jsonl" DISPATCH_REWAKE_SECS=0)
E_HASBBB=$(printf '%s' "$OUT_E" | jq -r '[.payload.dispatch_events[]?.value.task_id]|index("req-BBB")!=null')
check "E later task surfaced while earlier still pending" "true" "$E_HASBBB"

echo "----"
echo "RESULT: pass=$pass fail=$fail"
[[ $fail -eq 0 ]]
