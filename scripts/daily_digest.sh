#!/usr/bin/env bash
# daily_digest.sh — 오늘 크론 실행 결과를 모아 **날짜별 디스코드 스레드**에 올린다.
# 승관님 요청(2026-12-12 00:46): "크론으로 찍은 걸 일자마다 디스코드 스레드로 전송하면 좋겠습니다"
#
# 하는 일:
#   1) 오늘(KST) 실행된 크론 run 기록을 모은다 — 결과 요약이 있는 것만.
#   2) 크론별로 묶어 "제목 — 요약" 형태의 한 장 다이제스트를 만든다.
#   3) post_daily.py 로 그 날짜 스레드에 게시한다.
#
# 이 스크립트는 런타임의 cron 기록을 직접 읽을 수 없으므로, 각 크론이 남기는
# 결과 요약 파일($ROOT/state/cron_digest/YYYY-MM-DD.jsonl)을 소스로 쓴다.
# 크론 본문에서 마지막에 `bash scripts/cron_digest_add.sh "<제목>" "<요약>"` 을 부르면
# 그 줄이 오늘 파일에 쌓이고, daily_digest.sh 가 하루 한 번 스레드로 올린다.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
DIG="$ROOT/state/cron_digest"
DATE="$(TZ=Asia/Seoul date +%F)"
F="$DIG/$DATE.jsonl"
if [[ ! -s "$F" ]]; then
  echo "daily_digest: 오늘($DATE) 쌓인 크론 요약 없음"
  exit 0
fi
BODY="$(mktemp "${TMPDIR:-/tmp}/daily_digest_body.XXXXXX.md")"
trap 'rm -f "$BODY"' EXIT
python3 - "$F" "$DATE" <<'PY' > "$BODY"
import json, sys, collections
path, date = sys.argv[1], sys.argv[2]
by = collections.OrderedDict()
for line in open(path):
    line = line.strip()
    if not line:
        continue
    try:
        d = json.loads(line)
    except Exception:
        continue
    title = (d.get("title") or "").strip() or "크론"
    by.setdefault(title, []).append((d.get("ts") or "", (d.get("summary") or "").strip()))
print(f"# 📅 {date} 크론 다이제스트\n")
for title, items in by.items():
    print(f"## {title}")
    for ts, summary in items[-3:]:
        t = ts[11:16] if len(ts) >= 16 else ""
        first = summary.splitlines()[0] if summary else "(요약 없음)"
        print(f"- {('`'+t+'` ') if t else ''}{first}")
    print()
PY
python3 "$ROOT/scripts/post_daily.py" --file "$BODY" --title "오늘의 크론 결과 ($DATE)"
