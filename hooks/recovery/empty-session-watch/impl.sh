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

NEW="$(tail -n $(( TOTAL - LAST )) "$VIO" | jq -s -c '.' 2>/dev/null || echo '[]')"
if [[ "$NEW" == "[]" || -z "$NEW" ]]; then
  silent "unreadable"
fi

if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then
  printf '%s' "$TOTAL" > "$SEEN"
fi

PAYLOAD="$(jq -cn --argjson total "$TOTAL" --argjson last "$LAST" --argjson items "$NEW" \
  '{total:$total, previous:$last, empty_sessions:$items}')"
log "empty sessions detected" "$PAYLOAD"
wake "빈 세션(브리프 미전달) 의심 $(( TOTAL - LAST ))건" "$PAYLOAD"
