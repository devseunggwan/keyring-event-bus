#!/usr/bin/env bash
# 토픽의 모든 레코드를 빠르게 읽어 JSON Lines 로 낸다(파티션별 high_watermark 만큼만 -n 으로 읽어 즉시 종료).
# rpk topic consume --offset start 는 끝나지 않아 timeout 만큼 기다려야 한다. 이 헬퍼는 그 낭비를 없앤다.
set -euo pipefail
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
topic="${1:?topic required}"

DESC="$(timeout 10 rpk topic describe "$topic" --format json 2>/dev/null || true)"
[[ -z "$DESC" ]] && exit 0

printf '%s' "$DESC" | jq -r '.[0].partitions[] | "\(.partition) \(.high_watermark)"' | while read -r p hw; do
  [[ -z "$p" ]] && continue
  [[ "$hw" -le 0 ]] && continue
  timeout 12 rpk topic consume "$topic" -p "$p" -o 0 -n "$hw" --format json 2>/dev/null \
    | jq -c --argjson p "$p" '{partition:$p, offset:.offset, value:.value}' || true
done
