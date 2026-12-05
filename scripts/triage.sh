#!/usr/bin/env bash
# Triage: orchestration.tasks 의 새 레코드를 판정해 orchestration.triage 에 쓴다.
# 처리한 (partition,offset) 을 state/triage.seen.json 에 모아 두고, 아직 안 본 것만 처리한다.
set -euo pipefail
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SEEN="$ROOT/state/triage.seen.json"
mkdir -p "$ROOT/state"
[[ -f "$SEEN" ]] || echo '[]' > "$SEEN"

RAW="$("$ROOT/scripts/consume_all.sh" orchestration.tasks 2>/dev/null | jq -c -s '.' 2>/dev/null || echo '[]')"
[[ "$RAW" == "[]" ]] && { echo "triage: no tasks"; exit 0; }

n=0
while IFS= read -r r; do
  [[ -z "$r" ]] && continue
  key="$(printf '%s' "$r" | jq -r '"\(.partition):\(.offset)"')"
  if jq -e --arg k "$key" 'index($k)' "$SEEN" >/dev/null 2>&1; then continue; fi

  v="$(printf '%s' "$r" | jq -c '.value | fromjson? // {}')"
  tid="$(printf '%s' "$v" | jq -r '.task_id // "unknown"')"
  title="$(printf '%s' "$v" | jq -r '.title // ""')"
  goal="$(printf '%s' "$v" | jq -r '.goal // ""')"
  dps="$(printf '%s' "$v" | jq -c '.decision_points // []')"
  ctx="$(printf '%s' "$v" | jq -c '.context // {}')"
  lane="$(printf '%s' "$v" | jq -r '.lane // ""')"
  text="$title $goal"

  if [[ -z "$lane" || "$lane" == "null" ]]; then
    shopt -s nocasematch
    if [[ "$text" =~ (사야|구매|결제|예약|발송|보내|전화|주문|로그인|인증) ]]; then lane="external"
    elif [[ "$text" =~ (만들|작성|문서|pdf|리포트|앱|코드|구현|정리) ]]; then lane="build"
    elif [[ "$text" =~ (확인|점검|상태|삭제|세어|세기|목록|health) ]]; then lane="ops"
    elif [[ "$text" =~ (골라|골라야|선택해|선택할|정해|정해야|어느|할까|결정해|결정할|결정이 필요) ]]; then lane="decision"
    else lane="research"; fi
    shopt -u nocasematch
  fi

  # 사용자가 정할 지점이 있으면, 외부 실행이 아닌 한 decision 이 먼저다
  if [[ "$(printf '%s' "$dps" | jq 'length')" -gt 0 && "$lane" != "external" ]]; then
    lane="decision"
  fi

  jq -cn --arg task_id "$tid" --arg lane "$lane" --arg title "$title" \
     --argjson partition "$(printf '%s' "$r" | jq '.partition')" \
     --argjson offset "$(printf '%s' "$r" | jq '.offset')" \
     --argjson decision_points "$dps" \
     --argjson context "$ctx" \
     '{task_id:$task_id, lane:$lane, title:$title, partition:$partition, offset:$offset, decision_points:$decision_points, context:$context, decided_at:(now|todate)}' \
    | rpk topic produce orchestration.triage -f '%v' >/dev/null

  jq --arg k "$key" '. + [$k]' "$SEEN" > "$SEEN.tmp" && mv "$SEEN.tmp" "$SEEN"
  echo "triage: $tid -> $lane"
  n=$((n+1))
done < <(printf '%s' "$RAW" | jq -c '.[]')

echo "triage: $n new task(s)"
