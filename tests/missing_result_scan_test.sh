#!/usr/bin/env bash
# missing_result_scan.py 회귀 테스트 — 브로커 없이 파일 입력으로 판정 로직만 검증한다.
# 시나리오: 결과 있음(통과) / 결과 없음(적발) / 유예 이내(무시) / test 접두(제외) /
#           placeholder chat_id(제외) / decision 대기(제외) / 이미 결과 있는 task(제외).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCAN="$ROOT/scripts/missing_result_scan.py"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pass=0; fail=0
check() { if [[ "$2" == "$3" ]]; then echo "PASS | $1 | expected=$2 actual=$3"; pass=$((pass+1));
  else echo "FAIL | $1 | expected=$2 actual=$3"; fail=$((fail+1)); fi; }

GRACE=600
# 고정 현재시각: 2026-12-06T10:00:00+09:00
NOW_ISO="2026-12-06T10:00:00+09:00"
# 유예 넘긴 배분 시각(20분 전)
OLD_TS="2026-12-06T09:40:00+09:00"
# 유예 이내 배분 시각(2분 전)
NEW_TS="2026-12-06T09:58:00+09:00"

DISP="$TMP/dispatched.jsonl"
RESULTS="$TMP/results.jsonl"
DECISIONS="$TMP/decisions.jsonl"
: > "$RESULTS"; : > "$DECISIONS"

# --- fixtures ---
# A: verified, old, 결과 있음 → 통과(적발 안 됨)
# B: verified, old, 결과 없음 → 적발
# C: verified, 유예 이내 → 무시
# D: test 접두, old, 결과 없음 → 제외
# E: placeholder chat_id, old, 결과 없음 → 제외
# F: verified, old, decision_requests 에 있음 → 제외
# G: verified=false → 제외
cat > "$DISP" <<EOF
{"task_id":"req-A","chat_id":"chat-a","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-B","chat_id":"chat-b","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-C","chat_id":"chat-c","dispatched_at":"$NEW_TS","verified":true}
{"task_id":"test-D","chat_id":"chat-d","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-E","chat_id":"(handled-in-console)","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-F","chat_id":"chat-f","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-G","chat_id":"chat-g","dispatched_at":"$OLD_TS","verified":false}
{"task_id":"req-H","chat_id":"chat-h","dispatched_at":"$OLD_TS","verified":true,"status":"closed"}
{"task_id":"req-I","chat_id":"chat-i","dispatched_at":"2026-12-04T10:00:00+09:00","verified":true}
EOF
# A 결과 있음, H 는 closed 이므로 결과 없어도 제외
printf '%s\n' '{"value":{"task_id":"req-A","summary":"done"}}' > "$RESULTS"
# F 는 decision 대기
printf '%s\n' '{"value":{"task_id":"req-F","title":"결정 필요"}}' > "$DECISIONS"

run_scan() { # state_dir
  local sd="$1"
  env KEYRING_BUS_ROOT="$ROOT" MISSING_RESULT_STATE_DIR="$sd" \
    MISSING_RESULT_DISPATCHED_FILE="$DISP" \
    MISSING_RESULT_RESULTS_FILE="$RESULTS" \
    MISSING_RESULT_DECISION_REQUESTS_FILE="$DECISIONS" \
    MISSING_RESULT_GRACE_SECS="$GRACE" MISSING_RESULT_NOW="$NOW_ISO" \
    python3 "$SCAN"
}

mkdir -p "$TMP/s1"
OUT=$(run_scan "$TMP/s1")
MISSING_IDS=$(printf '%s' "$OUT" | grep -oE 'MISSING req-[A-Z]+|MISSING test-[A-Z]+' | awk '{print $2}' | sort -u)

# --- assertions ---
check "B 결과 없음 → 적발" "yes" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-B' && echo yes || echo no)"
check "A 결과 있음 → 통과" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-A' && echo yes || echo no)"
check "C 유예 이내 → 무시" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-C' && echo yes || echo no)"
check "D test 접두 → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'test-D' && echo yes || echo no)"
check "E placeholder → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-E' && echo yes || echo no)"
check "F decision 대기 → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-F' && echo yes || echo no)"
check "G verified=false → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-G' && echo yes || echo no)"
check "H closed → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-H' && echo yes || echo no)"
check "I lookback 초과(2일 전) → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-I' && echo yes || echo no)"

# 적발 로그 줄 수: 신규 적발은 B 하나뿐
LOG_LINES=$(grep -c . "$TMP/s1/missing_results.jsonl" 2>/dev/null || echo 0)
check "신규 적발 로그 = 1건(B)" "1" "$LOG_LINES"
check "적발 로그 task_id = req-B" "req-B" "$(head -1 "$TMP/s1/missing_results.jsonl" | jq -r .task_id)"

# 스냅샷 현재 유효 후보: B 하나
SNAP=$(jq -r '[.missing[].task_id]|join(",")' "$TMP/s1/missing_results.json")
check "스냅샷 후보 = req-B" "req-B" "$SNAP"

# 재실행해도 같은 task 는 다시 로그되지 않는다(중복 방지)
run_scan "$TMP/s1" >/dev/null
LOG_LINES2=$(grep -c . "$TMP/s1/missing_results.jsonl" 2>/dev/null || echo 0)
check "재실행 후 로그 그대로 = 1건" "1" "$LOG_LINES2"

# 결과가 나중에 발행되면 후보에서 빠진다(해결).
printf '%s\n' '{"value":{"task_id":"req-B","summary":"late result"}}' >> "$RESULTS"
OUT2=$(run_scan "$TMP/s1")
SNAP2=$(jq -r '[.missing[].task_id]|join(",")' "$TMP/s1/missing_results.json")
check "결과 발행 후 후보 사라짐" "" "$SNAP2"

echo "----"
echo "pass=$pass fail=$fail"
[[ "$fail" -eq 0 ]] && echo "MISSING_RESULT_OK" || { echo "MISSING_RESULT_FAILED"; exit 1; }
