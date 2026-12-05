#!/usr/bin/env bash
# 오케스트레이션 파이프라인: tasks → triage → dispatch.
# 훅(orchestrator_pipeline_watch)이 이 스크립트를 주기적으로 부른다.
# - 새 작업을 레인 판정해 orchestration.triage 에 쓴다
# - triage 결과를 decision_requests(디스코드) 또는 dispatch.queue(사이드 채팅 배분 대기)로 넘긴다
# 실제 사이드 채팅 생성/전달은 훅 알림을 받는 콘솔 채팅이 직접 한다(훅 작업자에겐 chat 도구가 없다).
set -euo pipefail
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BIN="$ROOT/scripts"
OUT="$("$ROOT/scripts/triage.sh" 2>&1 || true)"
echo "$OUT"
DOUT="$(python3 "$ROOT/scripts/dispatcher.py" 2>&1 || true)"
echo "$DOUT"

# 질문 누락 적발: 10분에 한 번만 돈다(결과 토픽을 훑으므로 매 10초는 과함).
STAMP="$ROOT/state/audit_last_run"
NOW=$(date +%s)
LAST=$(cat "$STAMP" 2>/dev/null || echo 0)
if [[ $((NOW - LAST)) -ge 600 ]]; then
  echo "$NOW" > "$STAMP"
  AOUT="$(python3 "$ROOT/scripts/audit_missing_questions.py" 2>&1 || true)"
  echo "$AOUT"
fi

# 유지보수(로그 로테이션·stale pid·오래된 backup): 하루 1회만.
# 완료 시각은 maintenance 가 **성공했을 때만** 기록한다(#14). 실패하면 시각을 남기지 않아
# 다음 폴에서 다시 시도되고, 실패 상태가 조용히 24시간 묻히지 않는다.
MSTAMP="$ROOT/state/maintenance_last_run"
MLAST=$(cat "$MSTAMP" 2>/dev/null || echo 0)
if [[ $((NOW - MLAST)) -ge 86400 ]]; then
  if MOUT="$("$ROOT/scripts/maintenance.sh" 2>&1)"; then
    echo "$NOW" > "$MSTAMP"
    echo "$MOUT"
  else
    echo "maintenance: FAILED (will retry next poll)"
    echo "$MOUT"
  fi
fi
