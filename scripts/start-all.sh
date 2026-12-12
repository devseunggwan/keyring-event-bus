#!/usr/bin/env bash
# 오케스트레이터 전체 기동: 레드판다 + 디스코드 브리지.
# VM 교체 뒤 이 스크립트 하나로 원상복구된다. 이미 떠 있으면 건너뛴다.
#
# 두 프로세스 모두 systemd 과도 유닛으로 띄운다(start-redpanda.sh / start-bridge.sh).
# 셸 백그라운드로 띄우면 도구 호출용 임시 cgroup 이 정리될 때 같이 죽어
# 2026-12-06 01:19~01:37 사이 3회 재기동하는 일이 있었다.
set -euo pipefail
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
mkdir -p "$ROOT/logs" "$ROOT/state"

export RPK_BROKERS="127.0.0.1:9092"

# 0) 레드판다 바이너리 (/opt 는 VM 교체로 사라진다 → 홈의 .deb 로 재설치)
"$ROOT/scripts/ensure-redpanda.sh" || { echo "redpanda install failed"; exit 1; }

# 1) 레드판다
if timeout 5 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; then
  echo "redpanda: already healthy"
else
  "$ROOT/scripts/start-redpanda.sh" || { echo "redpanda failed"; exit 1; }
fi

# 2) 디스코드 브리지 (토큰은 파일에서 읽어 systemd --setenv 로만 넘긴다)
"$ROOT/scripts/start-bridge.sh" || { rc=$?; echo "discord bridge failed"; exit "$rc"; }
