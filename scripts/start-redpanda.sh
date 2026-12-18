#!/usr/bin/env bash
# 오케스트레이터(레드판다) 실행 래퍼.
# 반드시 systemd 의 과도 유닛으로 띄운다. 셸에서 nohup 으로 띄우면 도구 호출용
# 임시 cgroup(hatch-tool-prepared-*)에 갇혀, 그 도구 호출이 끝나며 cgroup 이
# 정리될 때 레드판다도 같이 죽는다(2026-12-06 01:2x 에 18분 사이 3회 재기동한 원인).
set -euo pipefail
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
CFG="$ROOT/conf/redpanda.yaml"
PIDFILE="$ROOT/state/redpanda.pid"
LOG="$ROOT/logs/redpanda.log"
UNIT="praxis-redpanda"
mkdir -p "$ROOT/state" "$ROOT/logs" "$ROOT/redpanda-data" "$ROOT/redpanda-coredump"

export RPK_BROKERS="127.0.0.1:9092"

# pidfile 검사: PID 재사용으로 무관한 프로세스가 같은 번호를 잡으면 kill -0 이
# 통과해 레드판다가 죽어 있는데도 "이미 실행 중"으로 건너뛰는 일이 있었다
# (2026-12-06 05:36, pidfile 1758 이 다른 프로세스에 재사용됨).
# A pidfile only records a PID; it does not prove Redpanda is serving. On
# 2026-12-19 02:05 the pidfile pointed at a dead PID, the guard printed
# "already running", exit 0 was returned, and start-all.sh reported success
# with Redpanda down. Treat readiness as the authority: only skip startup when
# the admin readiness endpoint actually answers.
ADMIN_API="${REDPANDA_ADMIN_API:-127.0.0.1:9644}"
_ready() { timeout 3 curl -sf "http://${ADMIN_API}/v1/status/ready" >/dev/null 2>&1; }
_ready_wait() { for _ in 1 2 3; do _ready && return 0; sleep 1; done; return 1; }

if systemctl is-active --quiet "$UNIT" 2>/dev/null; then
  if _ready_wait; then
    echo "already running systemd unit $UNIT"
    exit 0
  fi
  echo "systemd unit $UNIT active but not ready; restarting"
  systemctl stop "$UNIT" 2>/dev/null || true
  for _ in $(seq 1 10); do systemctl is-active --quiet "$UNIT" || break; sleep 1; done
fi

if [[ -f "$PIDFILE" ]]; then
  _pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  if [[ -n "$_pid" ]] && kill -0 "$_pid" 2>/dev/null \
     && tr '\0' ' ' < "/proc/$_pid/cmdline" 2>/dev/null | grep -q redpanda && _ready_wait; then
    echo "already running pid $_pid"
    exit 0
  fi
  echo "removing stale pidfile $_pid"
  rm -f "$PIDFILE"
fi

# seastar cannot read the cgroup v2 memory.max file inside this VM, so it sizes
# itself from host RAM and gets OOM-killed by the runtime-cell cap.
# The runtime cell cap varies between deployments (observed ~1.29-1.38GiB);
# a 1200M reservation leaves no room for the bridge, browser tasks and the
# agent itself, so Redpanda was OOM-killed repeatedly. Actual RSS with these
# settings is ~180MB. Keep the reservation well under the cell cap and let the
# environment override it when a larger cell is available.
#   REDPANDA_SMP     shards (default 1)
#   REDPANDA_MEMORY  memory reservation (default 512M)
systemd-run --unit="$UNIT" --collect --quiet \
  --property=StandardOutput=append:"$LOG" \
  --property=StandardError=append:"$LOG" \
  --property=Restart=no \
  /opt/redpanda/bin/redpanda --redpanda-cfg "$CFG" \
  --smp "${REDPANDA_SMP:-1}" --memory "${REDPANDA_MEMORY:-512M}" \
  --reserve-memory=0M --overprovisioned --unsafe-bypass-fsync=true --lock-memory=false

# systemd 유닛의 MainPID 를 pidfile 에 남겨 기존 점검 경로와 호환한다.
systemctl show -p MainPID --value "$UNIT" > "$PIDFILE" 2>/dev/null || true
echo "started systemd unit $UNIT pid $(cat "$PIDFILE" 2>/dev/null)"

# ready 대기 (최대 60초)
# rpk 를 1초 간격으로 띄우면 그 자체가 이 셀의 메모리를 압박해 OOM 을 부른다
# (rpk 한 번에 ~12MB anon + ~48MB shm, 2026-12-17 관측). 그래서 가벼운 HTTP
# readiness 엔드포인트를 넉넉한 간격으로 확인한다. ADMIN_API 가 다르면 rpk 로
# 한 번만 확인하는 경로로 물러난다.
for _ in $(seq 1 "${REDPANDA_READY_ATTEMPTS:-30}"); do
  if timeout 3 curl -sf "http://${ADMIN_API}/v1/status/ready" >/dev/null 2>&1; then
    echo "healthy"
    exit 0
  fi
  sleep 2
done
if timeout 10 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; then
  echo "healthy"
  exit 0
fi
echo "started but not healthy yet; see $LOG" >&2
exit 1
