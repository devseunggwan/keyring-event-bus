#!/usr/bin/env bash
# 오케스트레이터(레드판다) 실행 래퍼.
# 시스템 유닛이 아니라 이 스크립트를 세션·예약 작업에서 띄운다(VM 교체 후 복구는 예약 작업이 맡는다).
set -euo pipefail
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
CFG="$ROOT/conf/redpanda.yaml"
PIDFILE="$ROOT/state/redpanda.pid"
LOG="$ROOT/logs/redpanda.log"
mkdir -p "$ROOT/state" "$ROOT/logs" "$ROOT/redpanda-data" "$ROOT/redpanda-coredump"

export RPK_BROKERS="127.0.0.1:9092"

if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE" 2>/dev/null)" 2>/dev/null; then
  echo "already running pid $(cat "$PIDFILE")"
  exit 0
fi

nohup /opt/redpanda/bin/redpanda --redpanda-cfg "$CFG" \
  --reserve-memory=0M --overprovisioned --unsafe-bypass-fsync=true --lock-memory=false \
  >> "$LOG" 2>&1 &
echo $! > "$PIDFILE"
echo "started pid $(cat "$PIDFILE")"

# ready 대기 (최대 60초)
for i in $(seq 1 60); do
  if timeout 5 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; then
    echo "healthy"
    exit 0
  fi
  sleep 1
done
echo "started but not healthy yet; see $LOG" >&2
exit 1
