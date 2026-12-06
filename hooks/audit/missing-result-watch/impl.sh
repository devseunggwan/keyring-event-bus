#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../_lib" && pwd)/runtime.sh"

# 결과 누락 적발 → 콘솔 wake.
# missing_result_scan.py 가 dispatched.jsonl(verified:true, 미종료) 중 유예시간(기본 600초)이
# 지나도 orchestration.results 에 결과가 없는 작업을 state/missing_results.jsonl 에 적는다.
# 이 훅은 신규 적발이 있으면 콘솔을 깨운다. 자동 재발행은 하지 않는다(결과 본문을 모른다) —
# 콘솔이 해당 작업 채팅에 "결과 발행하라"고 지시한다.
python3 "$KEYRING_BUS_ROOT/scripts/missing_result_scan.py" >/dev/null 2>&1 || true

VIO="$KEYRING_BUS_ROOT/state/missing_results.jsonl"
CURRENT="$KEYRING_BUS_ROOT/state/missing_results.json"
SEEN="$KEYRING_HOOK_STATE/missing_results.seen"
mkdir -p "$KEYRING_HOOK_STATE"

if [[ ! -f "$VIO" ]]; then
  silent "no missing-result log"
fi

TOTAL="$(grep -c . "$VIO" 2>/dev/null || true)"
if [[ -z "$TOTAL" ]]; then TOTAL=0; fi
LAST=0
if [[ -f "$SEEN" ]]; then LAST="$(cat "$SEEN" 2>/dev/null || echo 0)"; fi
if [[ -z "$LAST" ]]; then LAST=0; fi

if [[ "$TOTAL" -le "$LAST" ]]; then
  silent "no new missing-result"
fi

# 이력 로그의 새 줄 중, 지금도 유효한 후보(.missing)만 콘솔에 알린다.
# 그 사이 결과가 발행돼 스냅샷에서 빠진 작업은 해결된 것이므로 깨우지 않는다.
# 스냅샷을 읽지 못하거나 jq 가 실패하면 seen 을 전진시키지 않고 종료(다음 폴 재시도).
if [[ ! -r "$CURRENT" ]]; then
  silent "snapshot unreadable; not advancing seen"
fi
if ! NEW="$(tail -n $(( TOTAL - LAST )) "$VIO" \
  | jq -s -c --slurpfile cur "$CURRENT" '
      ($cur[0].missing // []) as $live
      | map(select(.task_id as $t | ($live | map(.task_id) | index($t)) != null))
    ' 2>/dev/null)"; then
  silent "filter failed; not advancing seen"
fi

if [[ "${KEYRING_HOOK_DRY_RUN:-0}" != "1" ]]; then
  printf '%s' "$TOTAL" > "$SEEN"
fi

if [[ "$NEW" == "[]" || -z "$NEW" ]]; then
  silent "no new unresolved missing-result"
fi

PAYLOAD="$(jq -cn --argjson total "$TOTAL" --argjson last "$LAST" --argjson items "$NEW" \
  '{total:$total, previous:$last, missing_results:$items}')"
log "missing results detected" "$PAYLOAD"
wake "결과 미발행 의심 $(printf '%s' "$NEW" | jq 'length')건 (results 토픽에 결과 없음)" "$PAYLOAD"
