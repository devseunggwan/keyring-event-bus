#!/usr/bin/env bash
# missing_result_scan.py 회귀 테스트 — 브로커 없이 파일 입력으로 판정 로직만 검증한다.
# 2026-12-06 오탐 수정 반영:
#   · 유예 기본 45분(2700s)
#   · 채팅 생존(liveness) 판정: closed 기록 있으면 적발, 유예 이내면 제외,
#     유예 초과+closed 없음이면 unknown-liveness 로 적발
#   · 같은 task 재알림 30분 스로틀
# 시나리오: 결과 있음(통과) / 유예 이내(제외) / 유예 초과+closed(적발) /
#           유예 초과+closed 없음(unknown-liveness 적발) / test 접두(제외) /
#           placeholder chat_id(제외) / decision 대기(제외) / verified=false(제외) /
#           status=closed(제외) / lookback 초과(제외) / 재알림 스로틀.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCAN="$ROOT/scripts/missing_result_scan.py"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pass=0; fail=0
check() { if [[ "$2" == "$3" ]]; then echo "PASS | $1 | expected=$2 actual=$3"; pass=$((pass+1));
  else echo "FAIL | $1 | expected=$2 actual=$3"; fail=$((fail+1)); fi; }

GRACE=2700          # 45분
REALERT=1800        # 30분
NOW_ISO="2026-12-06T12:00:00+09:00"
# 유예 넘긴 배분(50분 전) / 유예 이내(10분 전) / 유예 아주 이전(5분 전) / lookback 초과(2일 전)
OLD_TS="2026-12-06T11:10:00+09:00"
NEAR_TS="2026-12-06T11:50:00+09:00"
FRESH_TS="2026-12-06T11:55:00+09:00"
ANCIENT_TS="2026-12-04T12:00:00+09:00"

DISP="$TMP/dispatched.jsonl"
RESULTS="$TMP/results.jsonl"
DECISIONS="$TMP/decisions.jsonl"
CHAT_EVENTS="$TMP/chat_events.jsonl"
CHAT_CLOSED="$TMP/chat_closed.jsonl"
: > "$RESULTS"; : > "$DECISIONS"; : > "$CHAT_EVENTS"; : > "$CHAT_CLOSED"

# --- fixtures ---
# A: verified, 유예 초과, 결과 있음 → 통과
# B: verified, 유예 초과, 결과 없음, closed 기록 있음 → 적발(no-result-after-close)
# C: verified, 유예 이내 → 제외(진행 중)
# D: test 접두 → 제외
# E: placeholder chat_id → 제외
# F: verified, 유예 초과, decision_requests 에 있음 → 제외
# G: verified=false → 제외
# H: status=closed → 제외
# I: lookback 초과 → 제외
# J: verified, 유예 초과, 결과 없음, closed 없음, status=none → unknown-liveness 적발
# K: verified, 유예 초과, 결과 없음, chat_events 로 closed, status=none → 적발
cat > "$DISP" <<EOF
{"task_id":"req-A","chat_id":"chat-a","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-B","chat_id":"chat-b","dispatched_at":"$OLD_TS","verified":true,"status":"none"}
{"task_id":"req-C","chat_id":"chat-c","dispatched_at":"$FRESH_TS","verified":true}
{"task_id":"test-D","chat_id":"chat-d","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-E","chat_id":"(handled-in-console)","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-F","chat_id":"chat-f","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-G","chat_id":"chat-g","dispatched_at":"$OLD_TS","verified":false}
{"task_id":"req-H","chat_id":"chat-h","dispatched_at":"$OLD_TS","verified":true,"status":"closed"}
{"task_id":"req-I","chat_id":"chat-i","dispatched_at":"$ANCIENT_TS","verified":true}
{"task_id":"req-J","chat_id":"chat-j","dispatched_at":"$OLD_TS","verified":true,"status":"none"}
{"task_id":"req-K","chat_id":"chat-k","dispatched_at":"$OLD_TS","verified":true,"status":"none"}
EOF
printf '%s\n' '{"value":{"task_id":"req-A","summary":"done"}}' > "$RESULTS"
printf '%s\n' '{"value":{"task_id":"req-F","title":"결정 필요"}}' > "$DECISIONS"
# B, K 는 채팅이 정상 종료됐는데 결과만 빠진 경우
printf '%s\n' '{"task_id":"req-B","chat_id":"chat-b","status":"closed"}' > "$CHAT_CLOSED"
printf '%s\n' '{"value":{"task_id":"req-K","event":"closed","chat_id":"chat-k"}}' > "$CHAT_EVENTS"

run_scan() { # state_dir now_iso
  local sd="$1" nowv="${2:-$NOW_ISO}"
  env KEYRING_BUS_ROOT="$ROOT" MISSING_RESULT_STATE_DIR="$sd" \
    MISSING_RESULT_DISPATCHED_FILE="$DISP" \
    MISSING_RESULT_RESULTS_FILE="$RESULTS" \
    MISSING_RESULT_DECISION_REQUESTS_FILE="$DECISIONS" \
    MISSING_RESULT_CHAT_EVENTS_FILE="$CHAT_EVENTS" \
    MISSING_RESULT_CHAT_CLOSED_FILE="$CHAT_CLOSED" \
    MISSING_RESULT_ALERTS_FILE="$sd/missing_results.seen" \
    MISSING_RESULT_GRACE_SECS="$GRACE" MISSING_RESULT_REALERT_SECS="$REALERT" \
    MISSING_RESULT_NOW="$nowv" \
    python3 "$SCAN"
}

ids_of() { printf '%s' "$1" | grep -oE 'MISSING req-[A-Z]+' | awk '{print $2}' | sort -u; }
reasons_of() { jq -r '[.missing[] | "\(.task_id):\(.reason)"]|join(",")' "$1/missing_results.json"; }

mkdir -p "$TMP/s1"
OUT=$(run_scan "$TMP/s1")
MISSING_IDS=$(ids_of "$OUT")

# --- 판정 assertions ---
check "B 유예 초과+closed → 적발" "yes" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-B' && echo yes || echo no)"
check "J 유예 초과+closed 없음 → unknown-liveness 적발" "yes" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-J' && echo yes || echo no)"
check "K chat_events closed → 적발" "yes" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-K' && echo yes || echo no)"
check "A 결과 있음 → 통과" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-A' && echo yes || echo no)"
check "C 유예 이내 → 무시" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-C' && echo yes || echo no)"
check "D test 접두 → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'test-D' && echo yes || echo no)"
check "E placeholder → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-E' && echo yes || echo no)"
check "F decision 대기 → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-F' && echo yes || echo no)"
check "G verified=false → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-G' && echo yes || echo no)"
check "H closed → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-H' && echo yes || echo no)"
check "I lookback 초과 → 제외" "no" "$(printf '%s' "$MISSING_IDS" | grep -qx 'req-I' && echo yes || echo no)"

# --- reason 구분 assertions ---
REASONS="$(reasons_of "$TMP/s1")"
check "B reason = no-result-after-close" "req-B:no-result-after-close" \
  "$(printf '%s' "$REASONS" | tr ',' '\n' | grep '^req-B:' || true)"
check "J reason = unknown-liveness" "req-J:unknown-liveness" \
  "$(printf '%s' "$REASONS" | tr ',' '\n' | grep '^req-J:' || true)"

# 신규 적발 로그: B, J, K 3건
LOG_LINES=$(grep -c . "$TMP/s1/missing_results.jsonl" 2>/dev/null || echo 0)
check "신규 적발 로그 = 3건(B,J,K)" "3" "$LOG_LINES"

# 스냅샷 후보 = B,J,K
SNAP=$(jq -r '[.missing[].task_id]|sort|join(",")' "$TMP/s1/missing_results.json")
check "스냅샷 후보 = B,J,K" "req-B,req-J,req-K" "$SNAP"

# --- 재알림 스로틀: 같은 NOW 로 재실행하면 새 줄이 안 늘어난다 ---
run_scan "$TMP/s1" >/dev/null
LOG_LINES2=$(grep -c . "$TMP/s1/missing_results.jsonl" 2>/dev/null || echo 0)
check "같은 시각 재실행 → 로그 그대로 = 3건(스로틀)" "3" "$LOG_LINES2"

# 31분 뒤 재실행 → 다시 3건 append(30분 지남)
LATER_ISO="2026-12-06T12:31:00+09:00"
run_scan "$TMP/s1" "$LATER_ISO" >/dev/null
LOG_LINES3=$(grep -c . "$TMP/s1/missing_results.jsonl" 2>/dev/null || echo 0)
check "31분 뒤 재실행 → 재알림 3건 추가 = 6건" "6" "$LOG_LINES3"

# --- 결과가 나중에 발행되면 후보에서 빠진다(해결) ---
printf '%s\n' '{"value":{"task_id":"req-B","summary":"late result"}}' >> "$RESULTS"
printf '%s\n' '{"value":{"task_id":"req-J","summary":"late result"}}' >> "$RESULTS"
printf '%s\n' '{"value":{"task_id":"req-K","summary":"late result"}}' >> "$RESULTS"
run_scan "$TMP/s1" "$LATER_ISO" >/dev/null
SNAP2=$(jq -r '[.missing[].task_id]|sort|join(",")' "$TMP/s1/missing_results.json")
check "결과 발행 후 후보 사라짐" "" "$SNAP2"

# --- 유예 기본값이 2700(45분)인지: 유예 20분(1200s)이면 유예 이내가 되는 C 는 여전히 제외,
#     OLD_TS(50분) 는 적발. 20분 경과 케이스(MID)는 45분 유예에서 제외돼야 한다. ---
cat >> "$DISP" <<EOF
{"task_id":"req-MID","chat_id":"chat-mid","dispatched_at":"2026-12-06T11:40:00+09:00","verified":true}
EOF
# req-MID: 20분 경과, closed 없음 → 45분 유예 안이라 제외
mkdir -p "$TMP/s2"
OUT3=$(run_scan "$TMP/s2")
check "req-MID(20분, 유예 이내) → 제외" "no" \
  "$(ids_of "$OUT3" | grep -qx 'req-MID' && echo yes || echo no)"

# --- status 어휘 공유 회귀 (a)~(e): 콘솔 종료 표기를 결과 누락으로 오탐하지 않는지 ---
# (a) answered-in-chat + 결과 없음 → 무시
# (b) test-closed       + 결과 없음 → 무시
# (c) none              + 결과 없음 + 채팅 closed → 적발
# (d) done              + 결과 있음 → 무시
# (e) done              + 결과 없음 → 적발
DISP_V="$TMP/dispatched_vocab.jsonl"
RESULTS_V="$TMP/results_vocab.jsonl"
DECISIONS_V="$TMP/decisions_vocab.jsonl"
CHAT_EVENTS_V="$TMP/chat_events_vocab.jsonl"
CHAT_CLOSED_V="$TMP/chat_closed_vocab.jsonl"
: > "$DECISIONS_V"; : > "$CHAT_EVENTS_V"; : > "$CHAT_CLOSED_V"
cat > "$DISP_V" <<EOF
{"task_id":"req-VAC","chat_id":"chat-vac","dispatched_at":"$OLD_TS","verified":true,"status":"answered-in-chat"}
{"task_id":"req-VTC","chat_id":"chat-vtc","dispatched_at":"$OLD_TS","verified":true,"status":"test-closed"}
{"task_id":"req-VNC","chat_id":"chat-vnc","dispatched_at":"$OLD_TS","verified":true,"status":"none"}
{"task_id":"req-VDR","chat_id":"chat-vdr","dispatched_at":"$OLD_TS","verified":true,"status":"done"}
{"task_id":"req-VDN","chat_id":"chat-vdn","dispatched_at":"$OLD_TS","verified":true,"status":"done"}
{"task_id":"req-VMS1","chat_id":"chat-vms1","dispatched_at":"$OLD_TS","verified":true}
{"task_id":"req-VMS1","chat_id":"chat-vms1","dispatched_at":"$OLD_TS","verified":true,"status":"answered-in-chat"}
{"task_id":"req-VABS","chat_id":"chat-vabs","dispatched_at":"$OLD_TS","verified":true}
EOF
# (d) done + 결과 있음
printf '%s\n' '{"value":{"task_id":"req-VDR","summary":"done result"}}' > "$RESULTS_V"
# (c) none(명시) + 채팅 closed
printf '%s\n' '{"task_id":"req-VNC","chat_id":"chat-vnc","status":"closed"}' > "$CHAT_CLOSED_V"
# VABS: status 전무 + 채팅 closed → 경고만(적발 아님)
printf '%s\n' '{"task_id":"req-VABS","chat_id":"chat-vabs","status":"closed"}' >> "$CHAT_CLOSED_V"

run_scan_v() { # state_dir
  local sd="$1"
  env KEYRING_BUS_ROOT="$ROOT" MISSING_RESULT_STATE_DIR="$sd" \
    MISSING_RESULT_DISPATCHED_FILE="$DISP_V" \
    MISSING_RESULT_RESULTS_FILE="$RESULTS_V" \
    MISSING_RESULT_DECISION_REQUESTS_FILE="$DECISIONS_V" \
    MISSING_RESULT_CHAT_EVENTS_FILE="$CHAT_EVENTS_V" \
    MISSING_RESULT_CHAT_CLOSED_FILE="$CHAT_CLOSED_V" \
    MISSING_RESULT_ALERTS_FILE="$sd/missing_results.seen" \
    MISSING_RESULT_GRACE_SECS="$GRACE" MISSING_RESULT_REALERT_SECS="$REALERT" \
    MISSING_RESULT_NOW="$NOW_ISO" \
    python3 "$SCAN"
}
mkdir -p "$TMP/sv"
OUT_V=$(run_scan_v "$TMP/sv")
IDS_V=$(ids_of "$OUT_V")
check "(a) answered-in-chat + 결과 없음 → 무시" "no" \
  "$(printf '%s' "$IDS_V" | grep -qx 'req-VAC' && echo yes || echo no)"
check "(b) test-closed + 결과 없음 → 무시" "no" \
  "$(printf '%s' "$IDS_V" | grep -qx 'req-VTC' && echo yes || echo no)"
check "(c) none + 결과 없음 + 채팅 closed → 적발" "yes" \
  "$(printf '%s' "$IDS_V" | grep -qx 'req-VNC' && echo yes || echo no)"
check "(d) done + 결과 있음 → 무시" "no" \
  "$(printf '%s' "$IDS_V" | grep -qx 'req-VDR' && echo yes || echo no)"
check "(e) done + 결과 없음 → 적발" "yes" \
  "$(printf '%s' "$IDS_V" | grep -qx 'req-VDN' && echo yes || echo no)"
# (f) 같은 task_id 두 줄(첫 줄 status 없음, 둘째 줄 answered-in-chat) → 마지막 status 채택 → 무시
check "(f) 다중 레코드: 첫 줄 status없음 + 둘째 answered-in-chat → 무시" "no" \
  "$(printf '%s' "$IDS_V" | grep -qx 'req-VMS1' && echo yes || echo no)"
# (g) status 필드 전무 + 채팅 closed → 적발하지 않고 warnings 에만
check "(g) status 전무 + closed → 적발 안 함" "no" \
  "$(printf '%s' "$IDS_V" | grep -qx 'req-VABS' && echo yes || echo no)"
WARN_IDS=$(jq -r '[.warnings[].task_id]|join(",")' "$TMP/sv/missing_results.json" 2>/dev/null)
check "(g) status 전무 → warnings 에 기록" "yes" \
  "$(printf '%s' "$WARN_IDS" | grep -q 'req-VABS' && echo yes || echo no)"

echo "----"
echo "pass=$pass fail=$fail"
[[ "$fail" -eq 0 ]] && echo "MISSING_RESULT_OK" || { echo "MISSING_RESULT_FAILED"; exit 1; }
