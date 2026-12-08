#!/usr/bin/env bash
# Triage: orchestration.tasks 의 **새 레코드만** 파티션 오프셋 포인터로 읽어 판정하고
# orchestration.triage 에 쓴다.
# - 포인터: state/triage.offsets.json  ({"0":next,"1":next,...})
# - 매 폴마다 토픽 전체를 재읽기(O(n))하지 않고 새 레코드만 읽는다.
# - 처리 성공 후에만 포인터를 전진시킨다(중간 실패 시 다음 폴에서 재처리 → 최소 1회 전달).
set -euo pipefail
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
STATE_DIR="$ROOT/state"
OFFS="$STATE_DIR/triage.offsets.json"
mkdir -p "$STATE_DIR"
# 업그레이드 마이그레이션(#16): 이전 버전은 state/triage.seen.json 에 처리한 (p:o) 를 모았다.
# offset 파일이 없고 seen 이 있으면, seen 의 각 (partition:offset) 을 offset+1 로 시드해
# 이미 처리한 과거 레코드를 다시 triage 하지 않는다(오프셋 방식으로의 1회 이전).
if [[ ! -f "$OFFS" ]]; then
  SEEN="$STATE_DIR/triage.seen.json"
  if [[ -f "$SEEN" ]]; then
    python3 - "$SEEN" "$OFFS" <<'PY' || echo '{}' > "$OFFS"
import json, sys
try:
    seen = json.load(open(sys.argv[1]))
except Exception:
    seen = []
seed = {}
for k in seen:
    try:
        p, o = str(k).split(":")
        seed[p] = max(seed.get(p, 0), int(o) + 1)
    except Exception:
        pass
json.dump(seed, open(sys.argv[2], "w"))
PY
  else
    echo '{}' > "$OFFS"
  fi
fi

RAW="$(python3 "$ROOT/scripts/consume_new.py" orchestration.tasks "$OFFS" --max 200 2>/dev/null || true)"
[[ -z "$RAW" ]] && { echo "triage: no new tasks"; exit 0; }

n=0
while IFS= read -r r; do
  [[ -z "$r" ]] && continue
  part="$(printf '%s' "$r" | jq -r '.partition')"
  off="$(printf '%s' "$r" | jq -r '.offset')"

  v="$(printf '%s' "$r" | jq -c '.value | (if type=="string" then (fromjson? // {}) else . end)')"
  tid="$(printf '%s' "$v" | jq -r '.task_id // "unknown"')"
  title="$(printf '%s' "$v" | jq -r '.title // ""')"
  goal="$(printf '%s' "$v" | jq -r '.goal // ""')"
  dps="$(printf '%s' "$v" | jq -c '.decision_points // []')"
  ctx="$(printf '%s' "$v" | jq -c '.context // {}')"
  lane="$(printf '%s' "$v" | jq -r '.lane // ""')"
  text="$title $goal"

  # E2E/테스트 레코드(e2e- test- audit- verify 등 접두)는 실제 작업이 아니다.
  # 배분 파이프라인에 흘리지 않고 포인터만 전진시켜 재처리를 막는다(2026-12-05).
  tid_lc="$(printf '%s' "$tid" | tr '[:upper:]' '[:lower:]')"
  if [[ "$tid_lc" =~ ^(e2e-|test-|test_|audit-|audit_|verify|smoke|live-|probe) ]]; then
    jq --arg p "$part" --argjson nxt "$((off + 1))" '.[$p] = $nxt' "$OFFS" > "$OFFS.tmp" && mv "$OFFS.tmp" "$OFFS"
    echo "triage: skip test task $tid"
    continue
  fi

  # 레인 판정은 순수 로직 모듈(triage_lane.py)이 맡는다 — 어간 하나로 잡던 오분류를 막고
  # 답변·인용문을 external/decision 판정에서 뺀다. 판정 근거는 이 레코드의 필드뿐이다.
  #
  # lane_explicit: 이 레인이 사용자·크론이 직접 지정한 것인지. dispatcher 의
  #   "external 인데 실행 동작이 없다" 안전장치가 추론된 external 만 되돌리도록
  #   명시 레인 출처를 끝까지 보존한다(CodeRabbit #25-②).
  lane_explicit=false
  if [[ -n "$lane" && "$lane" != "null" ]]; then
    lane_explicit=true
  fi
  if [[ -z "$lane" || "$lane" == "null" ]]; then
    lane="$(jq -cn --arg title "$title" --arg goal "$goal" \
              --argjson dps "$dps" --argjson ctx "$ctx" \
              '{title:$title, goal:$goal, decision_points:$dps, context:$ctx}' \
            | python3 "$ROOT/scripts/triage_lane.py")"
    # 판정이 비어 돌아오면(모듈 오류 등) 가장 안전한 기본값으로 둔다.
    [[ -z "$lane" ]] && lane="research"
  fi

  # 사용자가 정할 지점이 있으면, 외부 실행이 아닌 한 decision 이 먼저다
  # (triage_lane.py 가 이미 반영하지만, 명시 lane 이 들어온 레코드도 같은 규칙을 지킨다)
  if [[ "$(printf '%s' "$dps" | jq 'length')" -gt 0 && "$lane" != "external" ]]; then
    lane="decision"
  fi

  # classified_text: 레인을 정한 바로 그 텍스트. dispatcher 의 안전장치가 task 의
  # title·context.goal 로 다시 조립하면 브리지가 context.goal 만 남긴 경우
  # ("원하는 것: 고객 안내" + 본문은 top-level goal) 판정 근거가 사라진다.
  # 텍스트를 못 넘기면 안전장치는 "모름"으로 다루고 승인 질문을 없애지 않는다(CodeRabbit #25-①).
  jq -cn --arg task_id "$tid" --arg lane "$lane" --arg title "$title" \
     --arg classified_text "$text" \
     --argjson lane_explicit "$lane_explicit" \
     --argjson partition "$part" \
     --argjson offset "$off" \
     --argjson decision_points "$dps" \
     --argjson context "$ctx" \
     '{task_id:$task_id, lane:$lane, title:$title, classified_text:$classified_text, lane_explicit:$lane_explicit, partition:$partition, offset:$offset, decision_points:$decision_points, context:$context, decided_at:(now|todate)}' \
    | rpk topic produce orchestration.triage -f '%v' >/dev/null

  # 처리 성공 → 이 레코드의 다음 오프셋으로 포인터 전진
  jq --arg p "$part" --argjson nxt "$((off + 1))" '.[$p] = $nxt' "$OFFS" > "$OFFS.tmp" && mv "$OFFS.tmp" "$OFFS"
  echo "triage: $tid -> $lane"
  n=$((n+1))
done < <(printf '%s\n' "$RAW")

echo "triage: $n new task(s)"
