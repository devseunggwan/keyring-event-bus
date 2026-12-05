#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../_lib" && pwd)/runtime.sh"

# orchestration.results 토픽을 파티션별 오프셋 포인터로 따라가며 새 결과만 콘솔에 깨운다.
# 콘솔이 결과를 놓쳐 작업 채팅이 안 지워지는 누락을 막는다(정리 3단계의 1단계 자동화).
export RPK_BROKERS="127.0.0.1:9092"
TOPIC="orchestration.results"
STATE_DIR="$KEYRING_HOOK_STATE"
mkdir -p "$STATE_DIR"
STATE_FILE="$STATE_DIR/orchestration_results.parts.json"

DESC="$(timeout 10 rpk topic describe "$TOPIC" --format json 2>/dev/null || true)"
if [[ -z "$DESC" ]]; then
  silent "redpanda unreachable"
fi

HW="$(printf '%s' "$DESC" | jq -c '[.[0].partitions[] | {(.partition|tostring): .high_watermark}] | add // {}' 2>/dev/null || true)"
if [[ -z "$HW" || "$HW" == "null" ]]; then
  silent "redpanda describe unparsable"
fi

LAST="{}"
if [[ -f "$STATE_FILE" ]]; then
  LAST="$(jq -c '.' "$STATE_FILE" 2>/dev/null || echo '{}')"
fi
if [[ -z "$LAST" || "$LAST" == "null" ]]; then LAST="{}"; fi

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

while IFS=$'\t' read -r part hw; do
  if [[ -z "$part" ]]; then continue; fi
  last="$(printf '%s' "$LAST" | jq -r --arg p "$part" '.[$p] // 0')"
  if [[ "$hw" -le "$last" ]]; then continue; fi
  take=$(( hw - last ))
  if [[ "$take" -gt 50 ]]; then take=50; fi
  timeout 15 rpk topic consume "$TOPIC" -p "$part" -o "$last" -n "$take" --format json 2>/dev/null \
    | jq -c --arg p "$part" '{partition: ($p|tonumber), offset: .offset, value: (.value | (try fromjson catch .))}' \
    >> "$TMP" 2>/dev/null || true
done < <(printf '%s' "$HW" | jq -r 'to_entries[] | "\(.key)\t\(.value)"')

if [[ ! -s "$TMP" ]]; then
  if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then printf '%s' "$HW" > "$STATE_FILE"; fi
  silent "no new result"
fi

# 이미 닫힌 작업(dispatched.jsonl 의 status=closed)은 다시 알리지 않는다.
DISPATCHED="$KEYRING_BUS_ROOT/state/dispatched.jsonl"
if [[ -f "$DISPATCHED" ]]; then
  CLOSED_IDS="$(jq -r 'select(.status=="closed") | .task_id' "$DISPATCHED" 2>/dev/null | sort -u | jq -R . | jq -s .)"
else
  CLOSED_IDS="[]"
fi
NEW="$(jq -c -s --argjson closed "$CLOSED_IDS" \
  '[ .[] | select(.value.task_id as $t | ($closed | index($t)) | not) ]' "$TMP")"

if [[ "$NEW" == "[]" || -z "$NEW" ]]; then
  if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then printf '%s' "$HW" > "$STATE_FILE"; fi
  silent "all results already closed"
fi

NEW_COUNT="$(printf '%s' "$NEW" | jq 'length')"
PAYLOAD="$(jq -cn --argjson hw "$HW" --argjson last "$LAST" --argjson results "$NEW" \
  '{high_watermark:$hw, previous:$last, results:$results}')"

if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then
  printf '%s' "$HW" > "$STATE_FILE"
fi

log "new result records" "$PAYLOAD"
wake "회수할 새 작업 결과 ${NEW_COUNT}건 (results 토픽)" "$PAYLOAD"
