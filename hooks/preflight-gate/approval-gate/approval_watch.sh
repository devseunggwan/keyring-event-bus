#!/usr/bin/env bash
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

RESULT="$(python3 "$HOME/workspace/orchestrator/scripts/approval_watch.py" 2>/dev/null || true)"
if [[ -z "$RESULT" ]]; then
  silent "approval_watch produced no output"
fi
# 스크립트 출력은 `HATCH_HOOK_RESULT:{...}` 한 줄이다. wake 의 payload 는 **순수 JSON** 이어야
# 한다(런타임이 jq -ce '.' 로 파싱). 접두어가 붙은 문자열을 그대로 넘기면 파싱이 실패해
# wake 가 통째로 죽고 승인이 콘솔에 전달되지 않는다(2026-12-13 PR-44 유실 사고).
JSON="$(printf '%s' "$RESULT" | sed -n 's/^HATCH_HOOK_RESULT://p')"
if [[ -z "$JSON" ]]; then
  # 접두어 없이 JSON 만 온 경우도 받아 준다.
  JSON="$RESULT"
fi
DECISION="$(printf '%s' "$JSON" | jq -r '.decision // "silent"' 2>/dev/null || echo silent)"
REASON="$(printf '%s' "$JSON" | jq -r '.reason // ""' 2>/dev/null || true)"
# payload 는 원문의 payload 필드만 넘긴다(decision·reason 은 wake 인자로 따로 간다).
PAYLOAD="$(printf '%s' "$JSON" | jq -c '.payload // {}' 2>/dev/null || echo '{}')"
if [[ -z "$PAYLOAD" || "$PAYLOAD" == "null" ]]; then PAYLOAD='{}'; fi

if [[ "$DECISION" == "wake" ]]; then
  wake "$REASON" "$PAYLOAD"
else
  silent "$REASON"
fi
