#!/usr/bin/env bash
# cron_digest_add.sh "<제목>" "<요약>" — 오늘 날짜 파일에 크론 결과 한 줄을 쌓는다.
# 크론 본문 마지막에서 부른다. daily_digest.sh 가 이것을 모아 스레드로 올린다.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
DIG="$ROOT/state/cron_digest"
mkdir -p "$DIG"
DATE="$(TZ=Asia/Seoul date +%F)"
TS="$(TZ=Asia/Seoul date +%FT%T%:z)"
python3 - "$DIG/$DATE.jsonl" "$1" "$2" "$TS" <<'PY'
import json, sys
path, title, summary, ts = sys.argv[1:5]
with open(path, "a") as f:
    f.write(json.dumps({"ts": ts, "title": title, "summary": summary}, ensure_ascii=False) + "\n")
print("digest added:", path)
PY
