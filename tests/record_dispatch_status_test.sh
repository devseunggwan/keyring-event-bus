#!/usr/bin/env bash
# record_dispatch.py 가 배분 시 status 를 남기는지, 그리고 그 레코드가 결과 없이
# 유예를 넘기면 missing_result_scan 이 실제로 적발하는지(탐지 살아있음)를 검증한다.
# 브로커 없이 파일 입력으로만 돈다(chat_event 발행 실패는 무시 — 행은 먼저 쓰인다).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RECORD="$ROOT/scripts/record_dispatch.py"
SCAN="$ROOT/scripts/missing_result_scan.py"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pass=0; fail=0
check() { if [[ "$2" == "$3" ]]; then echo "PASS | $1 | expected=$2 actual=$3"; pass=$((pass+1));
  else echo "FAIL | $1 | expected=$2 actual=$3"; fail=$((fail+1)); fi; }

# record_dispatch 가 쓰는 임시 루트(scripts 심링크로 chat_event/status_vocab 사용).
TROOT="$TMP/troot"
mkdir -p "$TROOT/state"
ln -s "$ROOT/scripts" "$TROOT/scripts"

# 1) --verified 기록 → tasks 테이블에 status:"dispatched" 가 있어야 한다.
KEYRING_BUS_ROOT="$TROOT" python3 "$RECORD" --verified task-status-1 chat-status-1 >/dev/null 2>&1 || true
DB="$TROOT/state/keyring.db"
STATUS="$(sqlite3 "$DB" "SELECT status FROM tasks WHERE task_id='task-status-1'" 2>/dev/null | head -1)"
check "record_dispatch 가 status=dispatched 기록" "dispatched" "$STATUS"

# 1-b) 모르는 플래그는 위치 인자로 흘러가지 않고 거부된다(2026-12-13 실사례: --task).
UNK="$(KEYRING_BUS_ROOT="$TROOT" python3 "$RECORD" --verified --task task-unk-1 chat-unk-1 2>&1)"
case "$UNK" in
  *unknown_flag*) check "모르는 플래그 거부" "yes" "yes" ;;
  *) check "모르는 플래그 거부" "yes" "no: $UNK" ;;
esac
BADROW="$(sqlite3 "$DB" "SELECT count(*) FROM tasks WHERE task_id='--task'" 2>/dev/null | head -1)"
check "거부된 호출은 행을 만들지 않는다" "0" "$BADROW"

# 이후 scan 테스트용 jsonl 을 DB 레코드로부터 만든다(scan 은 파일 입력 모드로 돈다).
ROW="$TROOT/state/dispatched.jsonl"
sqlite3 "$DB" "SELECT json_object('task_id',task_id,'chat_id',chat_id,'status',status,'dispatched_at',dispatched_at,'verified',json('true')) FROM tasks WHERE task_id='task-status-1'" > "$ROW" 2>/dev/null

# 2) --verified 없이 부르면 기록하지 않고 거부(exit 3).
KEYRING_BUS_ROOT="$TROOT" python3 "$RECORD" task-status-2 chat-status-2 >/dev/null 2>&1
check "unverified → exit 3" "3" "$?"
N2="$(sqlite3 "$DB" "SELECT COUNT(*) FROM tasks WHERE task_id='task-status-2'" 2>/dev/null || true)"
N2="${N2:-0}"
check "unverified → 미기록" "0" "$N2"

# 3) 탐지 살아있음: 그 레코드(status=dispatched, 결과 없음)가 유예 넘기면 적발.
SD="$TMP/sd"; mkdir -p "$SD"
: > "$SD/results.jsonl"; : > "$SD/dec.jsonl"; : > "$SD/ce.jsonl"; : > "$SD/cc.jsonl"
# '지금'을 레코드의 dispatched_at + 1시간으로 잡는다. 고정 날짜를 쓰면 그 날짜가
# 실제 오늘보다 과거가 되는 순간 나이가 음수가 되어(age < grace) 적발되지 않는다.
# 테스트가 달력에 의존하지 않도록 레코드에서 시각을 읽어 상대값으로 만든다.
DISPATCHED_AT="$(sqlite3 "$DB" "SELECT dispatched_at FROM tasks WHERE task_id='task-status-1'" 2>/dev/null | head -1)"
NOW_PLUS_1H="$(python3 - "$DISPATCHED_AT" <<'PYEOF'
import sys
from datetime import datetime, timedelta
try:
    dt = datetime.fromisoformat(sys.argv[1])
except Exception:
    sys.exit(1)
print((dt + timedelta(hours=1)).isoformat())
PYEOF
)"
check "테스트 기준시각 계산" "yes" "$([[ -n "$NOW_PLUS_1H" ]] && echo yes || echo no)"
OUT=$(env KEYRING_BUS_ROOT="$ROOT" MISSING_RESULT_STATE_DIR="$SD" \
  MISSING_RESULT_DISPATCHED_FILE="$ROW" \
  MISSING_RESULT_RESULTS_FILE="$SD/results.jsonl" \
  MISSING_RESULT_DECISION_REQUESTS_FILE="$SD/dec.jsonl" \
  MISSING_RESULT_CHAT_EVENTS_FILE="$SD/ce.jsonl" \
  MISSING_RESULT_CHAT_CLOSED_FILE="$SD/cc.jsonl" \
  MISSING_RESULT_ALERTS_FILE="$SD/seen" \
  MISSING_RESULT_GRACE_SECS="0" MISSING_RESULT_NOW="$NOW_PLUS_1H" \
  python3 "$SCAN" 2>&1)
check "status=dispatched+결과없음+유예초과 → 적발" "yes" \
  "$(printf '%s' "$OUT" | grep -q 'MISSING task-status-1' && echo yes || echo no)"

# 4) 결과가 발행되면 그 레코드는 후보에서 빠진다.
printf '%s\n' '{"value":{"task_id":"task-status-1","summary":"done"}}' > "$SD/results.jsonl"
OUT2=$(env KEYRING_BUS_ROOT="$ROOT" MISSING_RESULT_STATE_DIR="$SD" \
  MISSING_RESULT_DISPATCHED_FILE="$ROW" \
  MISSING_RESULT_RESULTS_FILE="$SD/results.jsonl" \
  MISSING_RESULT_DECISION_REQUESTS_FILE="$SD/dec.jsonl" \
  MISSING_RESULT_CHAT_EVENTS_FILE="$SD/ce.jsonl" \
  MISSING_RESULT_CHAT_CLOSED_FILE="$SD/cc.jsonl" \
  MISSING_RESULT_ALERTS_FILE="$SD/seen" \
  MISSING_RESULT_GRACE_SECS="0" MISSING_RESULT_NOW="$NOW_PLUS_1H" \
  python3 "$SCAN" 2>&1)
check "결과 발행 → 후보에서 빠짐" "no" \
  "$(printf '%s' "$OUT2" | grep -q 'MISSING task-status-1' && echo yes || echo no)"

echo "----"
echo "pass=$pass fail=$fail"
[[ "$fail" -eq 0 ]] && echo "RECORD_DISPATCH_OK" || { echo "RECORD_DISPATCH_FAILED"; exit 1; }
