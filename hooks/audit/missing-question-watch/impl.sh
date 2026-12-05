#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../_lib" && pwd)/runtime.sh"

# 질문 누락 적발(missing_questions.jsonl)에 새 항목이 생기면 콘솔을 깨운다.
# audit_missing_questions.py 가 needs_user/결정요구 표현이 있는데 decision_requests 에 없는 결과를 여기 적는다.
# 훅이 매 폴마다 감사도 직접 돌려 지연을 60초로 줄인다(파이프라인의 10분 가드와 별개, 오프셋 포인터라 중복 없음).
python3 "$KEYRING_BUS_ROOT/scripts/audit_missing_questions.py" >/dev/null 2>&1 || true

VIO="$KEYRING_BUS_ROOT/state/missing_questions.jsonl"
SEEN="$KEYRING_HOOK_STATE/missing_questions.seen"
mkdir -p "$KEYRING_HOOK_STATE"

if [[ ! -f "$VIO" ]]; then
  silent "no violations file"
fi

TOTAL="$(grep -c . "$VIO" 2>/dev/null || true)"
if [[ -z "$TOTAL" ]]; then TOTAL=0; fi
LAST=0
if [[ -f "$SEEN" ]]; then LAST="$(cat "$SEEN" 2>/dev/null || echo 0)"; fi
if [[ -z "$LAST" ]]; then LAST=0; fi

if [[ "$TOTAL" -le "$LAST" ]]; then
  silent "no new missing-question"
fi

NEW="$(tail -n $(( TOTAL - LAST )) "$VIO" | jq -s -c '.' 2>/dev/null || echo '[]')"
if [[ "$NEW" == "[]" || -z "$NEW" ]]; then
  silent "unreadable"
fi

if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then
  printf '%s' "$TOTAL" > "$SEEN"
fi

PAYLOAD="$(jq -cn --argjson total "$TOTAL" --argjson last "$LAST" --argjson items "$NEW" \
  '{total:$total, previous:$last, missing_questions:$items}')"
log "missing questions detected" "$PAYLOAD"
wake "질문 누락 의심 ${TOTAL}건 (스레드로 안 올라간 결정 가능성)" "$PAYLOAD"
