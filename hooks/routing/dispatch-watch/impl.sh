#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../_lib" && pwd)/runtime.sh"

# 1) 파이프라인(tasks→triage→dispatch)을 먼저 돌린다.
#    새 요청이 자동으로 레인 판정되고 orchestration.dispatch 토픽(및 호환 큐 파일)에 배분 이벤트로 들어간다.
"$KEYRING_BUS_ROOT/scripts/pipeline.sh" >/dev/null 2>&1 || true

# 2) orchestration.dispatch 토픽을 파티션별 오프셋 포인터로 따라가며 새 배분 이벤트만 모은다.
export RPK_BROKERS="127.0.0.1:9092"
TOPIC="orchestration.dispatch"
STATE_DIR="$KEYRING_HOOK_STATE"
mkdir -p "$STATE_DIR"
STATE_FILE="$STATE_DIR/orchestrator_dispatch.parts.json"

DESC="$(timeout 10 rpk topic describe "$TOPIC" --format json 2>/dev/null || true)"
if [[ -z "$DESC" ]]; then
  silent "redpanda unreachable"
fi

# {"0": hw, "1": hw, ...}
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
  silent "no new dispatch"
fi

# 이미 배분(dispatched.jsonl)했거나 닫힌 작업은 다시 알리지 않는다(idempotency).
DISPATCHED="$KEYRING_BUS_ROOT/state/dispatched.jsonl"
if [[ -f "$DISPATCHED" ]]; then
  DONE_IDS="$(jq -r '.task_id' "$DISPATCHED" 2>/dev/null | sort -u | jq -R . | jq -s .)"
else
  DONE_IDS="[]"
fi
NEW="$(jq -c -s --argjson done "$DONE_IDS" \
  '[ .[] | select(.value.state == "queued") | select(.value.task_id as $t | ($done | index($t)) | not) ]' "$TMP")"

if [[ "$NEW" == "[]" || -z "$NEW" ]]; then
  if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then printf '%s' "$HW" > "$STATE_FILE"; fi
  silent "all already dispatched"
fi

NEW_COUNT="$(printf '%s' "$NEW" | jq 'length')"
PAYLOAD="$(jq -cn --argjson hw "$HW" --argjson last "$LAST" --argjson events "$NEW" \
  '{high_watermark:$hw, previous:$last, dispatch_events:$events}')"

if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then
  printf '%s' "$HW" > "$STATE_FILE"
fi

log "new dispatch events" "$PAYLOAD"
wake "배분할 새 작업 ${NEW_COUNT}건 (dispatch 토픽)" "$PAYLOAD"
