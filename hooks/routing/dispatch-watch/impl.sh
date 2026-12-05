#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../_lib" && pwd)/runtime.sh"

# 1) 파이프라인(tasks→triage→dispatch)을 먼저 돌린다.
#    새 요청이 자동으로 레인 판정되고 orchestration.dispatch 토픽(및 호환 큐 파일)에 배분 이벤트로 들어간다.
"$KEYRING_BUS_ROOT/scripts/pipeline.sh" >/dev/null 2>&1 || true

# 2) 판정 엔진(dispatch_watch.py)이 dispatch 토픽을 따라가며 **아직 배분 안 된**
#    이벤트만 골라 wake payload 를 만든다. 핵심: 포인터(처리 완료 위치)는
#    dispatched.jsonl 에 실제 기록된(또는 테스트) 연속 지점까지만 전진한다.
#    미배분이 남아 있으면 다음 폴에서 다시 wake 된다 → "알림"을 "처리 완료"로
#    취급해 유실되던 결함을 막는다(2026-12-05 수정).
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
RESULT="$(python3 "$KEYRING_BUS_ROOT/scripts/dispatch_watch.py" 2>/dev/null || true)"
if [[ -z "$RESULT" ]]; then
  silent "dispatch_watch produced no output"
fi

DECISION="$(printf '%s' "$RESULT" | jq -r '.decision // "silent"' 2>/dev/null || echo silent)"
REASON="$(printf '%s' "$RESULT" | jq -r '.reason // ""' 2>/dev/null || echo "")"
PAYLOAD="$(printf '%s' "$RESULT" | jq -c '.payload // null' 2>/dev/null || echo null)"

if [[ "$DECISION" == "wake" ]]; then
  log "new dispatch events" "$PAYLOAD"
  wake "$REASON" "$PAYLOAD"
else
  silent "$REASON"
fi
