#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../_lib" && pwd)/runtime.sh"

# 빈 세션(브리프가 안 들어간 사이드 채팅) 감지 → 콘솔 wake.
# empty_session_scan.py 가 chat_events 를 오프셋 포인터로 따라가 created 만 있고
# dispatched 가 유예시간(기본 180초) 안에 없는 채팅을 state/empty_sessions.jsonl 에 적는다.
# 이 훅은 새 후보 줄 수(seen 카운터)가 늘면 콘솔을 깨운다. 자동 삭제는 하지 않는다
# (삭제 도구는 콘솔만 갖는다). 콘솔이 확인 후 chat_delete 한다.
python3 "$KEYRING_BUS_ROOT/scripts/empty_session_scan.py" >/dev/null 2>&1 || true

VIO="$KEYRING_BUS_ROOT/state/empty_sessions.jsonl"
SEEN="$KEYRING_HOOK_STATE/empty_sessions.seen"
mkdir -p "$KEYRING_HOOK_STATE"

if [[ ! -f "$VIO" ]]; then
  silent "no empty-session log"
fi

TOTAL="$(grep -c . "$VIO" 2>/dev/null || true)"
if [[ -z "$TOTAL" ]]; then TOTAL=0; fi
LAST=0
if [[ -f "$SEEN" ]]; then LAST="$(cat "$SEEN" 2>/dev/null || echo 0)"; fi
if [[ -z "$LAST" ]]; then LAST=0; fi

if [[ "$TOTAL" -le "$LAST" ]]; then
  silent "no new empty-session"
fi

# 이력 로그의 새 줄 중, 지금도 유효한 후보(.empty)만 콘솔에 알린다(#1).
# 로그에 남았어도 그 사이 dispatched/abandoned 되어 empty_sessions.json 의 .empty 에서
# 빠진 채팅은 해결된 것이므로 깨우지 않는다. seen 커서는 필터된 줄까지 포함해 전진한다.
#
# 단, 스냅샷(.empty)을 읽지 못했거나 jq 가 실패하면 **seen 을 전진시키지 않고 종료**한다(#0·#2).
# 그런 경우 '빈 결과'로 오인해 후보를 건너뛰면 복구할 수 없으므로, 다음 폴에서 다시 시도한다.
CURRENT="$KEYRING_BUS_ROOT/state/empty_sessions.json"
if [[ ! -r "$CURRENT" ]]; then
  silent "snapshot unreadable; not advancing seen"
fi
if ! NEW="$(tail -n $(( TOTAL - LAST )) "$VIO" \
  | jq -s -c --slurpfile cur "$CURRENT" '
      ($cur[0].empty // []) as $live
      | map(select(.chat_id as $c | ($live | map(.chat_id) | index($c)) != null))
    ' 2>/dev/null)"; then
  silent "filter failed; not advancing seen"
fi

if [[ "${KEYRING_HOOK_DRY_RUN:-0}" != "1" ]]; then
  printf '%s' "$TOTAL" > "$SEEN"
fi

if [[ "$NEW" == "[]" || -z "$NEW" ]]; then
  silent "no new unresolved empty-session"
fi

PAYLOAD="$(jq -cn --argjson total "$TOTAL" --argjson last "$LAST" --argjson items "$NEW" \
  '{total:$total, previous:$last, empty_sessions:$items}')"
log "empty sessions detected" "$PAYLOAD"
wake "빈 세션(브리프 미전달) 의심 $(printf '%s' "$NEW" | jq 'length')건" "$PAYLOAD"
