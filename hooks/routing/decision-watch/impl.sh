#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../_lib" && pwd)/runtime.sh"

# Redpanda orchestration.decisions 토픽을 파티션별 오프셋으로 따라가며 새 결정만 깨운다.
# (합계 high_watermark 만 보면, 다른 파티션에 늦게 들어온 레코드를 놓친다.)
export RPK_BROKERS="127.0.0.1:9092"
TOPIC="orchestration.decisions"
STATE_DIR="$KEYRING_HOOK_STATE"
mkdir -p "$STATE_DIR"
STATE_FILE="$STATE_DIR/redpanda_decisions.parts.json"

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
NEW_COUNT=0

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

if [[ -s "$TMP" ]]; then
  NEW_COUNT="$(grep -c . "$TMP" || true)"
fi

if [[ "$NEW_COUNT" -eq 0 ]]; then
  silent "no new decision"
fi

PAYLOAD="$(jq -cn --argjson hw "$HW" --argjson last "$LAST" --slurpfile recs "$TMP" \
  '{high_watermark:$hw, previous:$last, records:$recs}')"

if [[ "$KEYRING_HOOK_DRY_RUN" != "1" ]]; then
  printf '%s' "$HW" > "$STATE_FILE"
fi

log "new decision records" "$PAYLOAD"
wake "레드판다 orchestration.decisions 에 새 결정 ${NEW_COUNT}건" "$PAYLOAD"
