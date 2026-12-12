#!/usr/bin/env bash
# keyring.db 일 1회 백업 — state/backup/keyring-YYYYMMDD.db 로 복사, 최근 7개만 남긴다.
# 승관님 2026-12-12: "DB 파일을 하루 1회 state/backup/keyring-YYYYMMDD.db 로 복사, 보존 7일".
#
# WAL 모드라 실행 중에도 안전하게 백업하려면 sqlite3 .backup 을 쓴다(단순 cp 는 WAL 과
# 어긋날 수 있다). sqlite3 CLI 가 없으면 python sqlite3 backup API 로 폴백.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="${KEYRING_STATE_DIR:-$ROOT/state}"
DB="${KEYRING_DB_PATH:-$STATE/keyring.db}"
BACKUP_DIR="$STATE/backup"
KEEP="${KEYRING_DB_BACKUP_KEEP:-7}"
STAMP="$(TZ=Asia/Seoul date +%Y%m%d)"
DST="$BACKUP_DIR/keyring-$STAMP.db"

mkdir -p "$BACKUP_DIR"
[[ -f "$DB" ]] || { echo "no db at $DB — skip"; exit 0; }

if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "$DB" ".backup '$DST'"
else
  python3 - "$DB" "$DST" <<'PY'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src)
d = sqlite3.connect(dst)
with d:
    s.backup(d)
d.close(); s.close()
PY
fi
echo "backup -> $DST"

# 보존: 최신 KEEP 개만 남긴다.
ls -1t "$BACKUP_DIR"/keyring-*.db 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
  rm -f "$old" && echo "pruned $old"
done
