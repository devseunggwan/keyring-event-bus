#!/usr/bin/env bash
# 오케스트레이터 유지보수: 낮은 수준 누적 정리.
#  - redpanda.log 로테이션(> 10MB → copy-truncate, 프로세스 fd 유지)
#  - stale pid 파일 정리(pid 파일이 죽은 프로세스를 가리키면 삭제)
#  - 오래된 state/backup/ 디렉터리 정리(최근 KEEP 개만 유지)
# pipeline.sh 가 하루 1회 가드로 부른다. 개별 실행도 가능.
set -euo pipefail
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
LOGS="$ROOT/logs"
STATE="$ROOT/state"

RP_LOG="$LOGS/redpanda.log"
RP_MAX=$((10 * 1024 * 1024))   # 10MB
BACKUP_KEEP=5                  # 최근 5개 백업 디렉터리만 유지

echo "[maintenance] $(date '+%F %T')"
fail=0

# 1) redpanda.log 로테이션: 크면 .1 로 밀고 원본은 truncate(copy-truncate 로 fd 보존)
if [[ -f "$RP_LOG" ]]; then
  sz=$(stat -c %s "$RP_LOG" 2>/dev/null || echo 0)
  if [[ "$sz" -gt "$RP_MAX" ]]; then
    if cp -a "$RP_LOG" "$RP_LOG.1" && : > "$RP_LOG"; then
      echo "  redpanda.log rotated (${sz}B → .1)"
    else
      echo "  redpanda.log rotate FAILED (${sz}B)" >&2
      fail=1
    fi
  else
    echo "  redpanda.log ok (${sz}B)"
  fi
fi

# 2) stale pid 파일 정리: 파일이 가리키는 프로세스가 없으면 삭제
for pf in "$STATE"/*.pid; do
  [[ -f "$pf" ]] || continue
  pid=$(cat "$pf" 2>/dev/null || echo "")
  if [[ -z "$pid" ]] || ! kill -0 "$pid" 2>/dev/null; then
    rm -f "$pf"
    echo "  stale pid removed: $(basename "$pf") (was $pid)"
  fi
done

# 3) 오래된 backup 디렉터리 정리(최근 BACKUP_KEEP 개만)
if [[ -d "$STATE/backup" ]]; then
  mapfile -t dirs < <(ls -1d "$STATE"/backup/*/ 2>/dev/null | sort)
  n=${#dirs[@]}
  if [[ "$n" -gt "$BACKUP_KEEP" ]]; then
    remove=$(( n - BACKUP_KEEP ))
    for ((i=0; i<remove; i++)); do
      rm -rf "${dirs[$i]}"
      echo "  old backup removed: $(basename "${dirs[$i]}")"
    done
  fi
  echo "  backups kept: $(ls -1d "$STATE"/backup/*/ 2>/dev/null | wc -l)"
fi

echo "[maintenance] done"
exit "$fail"
