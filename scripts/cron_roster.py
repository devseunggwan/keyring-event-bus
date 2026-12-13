#!/usr/bin/env python3
"""cron_roster.py — 키링의 크론 명부와 "최근에 실제로 결과를 남겼는가".

승관님 지적(2026-12-12 10:51): "이벤트도 이벤트인데 이벤트를 발행하는 크론이 키링에서는
훨씬 중요해진 상황입니다" → 크론을 1급으로 본다. 크론이 조용히 죽거나 결과를 안 남기면
이벤트도 안 생기므로, 명부와 침묵을 같이 본다.

읽기 전용.
  - 비시스템 크론(system-cron.d 제외) 정의를 모은다.
  - 각 크론이 마지막으로 다이제스트에 남긴 날짜(state/cron_digest/*.jsonl)를 찾는다.
  - 주기 대비 너무 오래 조용하면 stale 로 표시한다.

사용: python3 scripts/cron_roster.py [--json]
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DIGEST_DIR = os.path.join(ROOT, "state", "cron_digest")
FIRST_SEEN = os.path.join(ROOT, "state", "cron_roster_first_seen.json")
# 다이제스트에 결과를 남길 필요가 없는 내부 크론(하네스 자체 운영).
INTERNAL_CRONS = {"orchestrator-autorecover", "heartbeat", "daily-cron-digest", "daily-harness-health",
                   "approval-executor"}
HOME = os.path.expanduser("~")
DEF_GLOBS = [
    os.path.join(HOME, "workspace", "cron.d", "**", "*.md"),
    os.path.join(HOME, "workspace", "goals", "*", "crons", "**", "*.md"),
]
KST = dt.timezone(dt.timedelta(hours=9))


def parse_front(path: str) -> dict:
    out = {}
    try:
        text = open(path, errors="replace").read()
    except Exception:
        return out
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if not m:
        return out
    fm = m.group(1)
    for line in fm.splitlines():
        mm = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
        if mm:
            k, v = mm.group(1), mm.group(2).strip()
            if v and not v.startswith("["):
                out[k] = v.strip("'\"")
    sk = re.search(r"^schedule_key:\s*(\S+)", fm, re.M)
    if sk:
        out["schedule_key"] = sk.group(1)
    else:
        # 파일명 <id>__<schedule_key>.md 에서 읽는다(프론트매터엔 없는 경우가 많다).
        base = os.path.basename(path)
        m2 = re.search(r"__(.+?)\.md$", base)
        if m2:
            out["schedule_key"] = m2.group(1)
        else:
            kind = re.search(r"^\s+kind:\s*(\S+)", fm, re.M)
            if kind:
                out["schedule_key"] = kind.group(1)
    out["_path"] = path
    return out


def stale_after_hours(schedule_key: str) -> float | None:
    """이 주기면 최소 이 시간 안에 한 번은 기록이 있어야 한다."""
    sk = (schedule_key or "").strip()
    # 프론트매터가 `schedule.kind: daily` 처럼 접미 없이 올 수 있다. 같은 뜻으로 맞춘다.
    if sk in ("daily", "weekly", "monthly", "hourly", "runonce"):
        sk = {"hourly": "interval@1h"}.get(sk, sk)
    m = re.match(r"interval@(\d+)([smh])", sk)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        secs = n * {"s": 1, "m": 60, "h": 3600}[unit]
        return max(secs * 3 / 3600, 1.0)
    if sk == "daily" or sk.startswith("daily@"):
        return 50.0          # 하루 + 여유
    if sk == "weekly" or sk.startswith("weekly@"):
        return 8 * 24.0
    if sk == "monthly" or sk.startswith("monthly@"):
        return 35 * 24.0
    return None


def digest_records() -> list[dict]:
    """다이제스트 한 줄 = 크론 한 번의 완료. 시각은 줄의 `ts`(KST ISO)를 쓴다.

    파일 이름의 날짜만 쓰면 자정 기준으로 나이가 부풀어, 방금 끝난 크론이 조용한 것으로
    잘못 잡힌다.
    """
    recs = []
    for p in sorted(glob.glob(os.path.join(DIGEST_DIR, "*.jsonl"))):
        date = os.path.basename(p)[:-6]
        try:
            for line in open(p, errors="replace"):
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                d["_date"] = date
                recs.append(d)
        except Exception:
            continue
    return recs


def _rec_time(r: dict) -> dt.datetime | None:
    ts = (r.get("ts") or "").strip()
    if ts:
        try:
            t = dt.datetime.fromisoformat(ts)
            return t if t.tzinfo else t.replace(tzinfo=KST)
        except Exception:
            pass
    d = r.get("_date") or ""
    if d:
        try:
            return dt.datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=KST)
        except Exception:
            pass
    return None


def _first_seen() -> dict:
    try:
        d = json.load(open(FIRST_SEEN))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_first_seen(d: dict) -> None:
    """고유 임시 파일 + os.replace 로 원자 교체. 두 프로세스가 동시에 저장해도 서로를 깨지 않는다."""
    try:
        os.makedirs(os.path.dirname(FIRST_SEEN), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(FIRST_SEEN), prefix=".cron_roster_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, FIRST_SEEN)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception:
        pass


def roster() -> list[dict]:
    recs = digest_records()
    first_seen = _first_seen()
    fs_changed = False
    by_job: dict[str, dt.datetime] = {}
    by_title: dict[str, dt.datetime] = {}
    for r in recs:
        t = _rec_time(r)
        if t is None:
            continue
        job = (r.get("job") or "").strip()
        title = (r.get("title") or "").strip()
        if job and (job not in by_job or t > by_job[job]):
            by_job[job] = t
        if title and (title not in by_title or t > by_title[title]):
            by_title[title] = t

    now = dt.datetime.now(KST)
    rows = []
    seen = set()
    for pattern in DEF_GLOBS:
        for path in glob.glob(pattern, recursive=True):
            fm = parse_front(path)
            jid = fm.get("id") or ""
            if not jid or jid in seen:
                continue
            seen.add(jid)
            last_dt = by_job.get(jid) or by_title.get(fm.get("title", ""))
            if last_dt:
                age_h = (now - last_dt).total_seconds() / 3600
                last = last_dt.strftime("%Y-%m-%d %H:%M")
            else:
                age_h = None
                last = ""
            sk = fm.get("schedule_key", "")
            limit = stale_after_hours(sk)
            # runonce 는 한 번 돌고 끝나므로 침묵이 정상이다. 판정에서 뺀다.
            recurring = not (sk.startswith("runonce") or sk.startswith("heartbeat"))
            internal = jid in INTERNAL_CRONS
            # 기록이 없을 때: 그 크론을 처음 관측한 시각을 저장해 두고, 유예(limit*2)가
            # 지나기 전엔 stale 로 보지 않는다(도입 첫날 전부 stale 이 되는 것을 막는다).
            grace_ok = False
            if age_h is None and limit is not None:
                now_iso = now.isoformat()
                if jid not in first_seen:
                    first_seen[jid] = now_iso
                    fs_changed = True
                try:
                    fs_dt = dt.datetime.fromisoformat(first_seen[jid])
                    grace_ok = (now - fs_dt).total_seconds() / 3600 < limit * 2
                except Exception:
                    grace_ok = True
            stale = bool(recurring and not internal and limit is not None
                         and not grace_ok and (age_h is None or age_h > limit))
            rows.append({
                "id": jid,
                "title": fm.get("title", ""),
                "enabled": (fm.get("enabled", "true").lower() != "false"),
                "schedule": fm.get("schedule_key", ""),
                "last_digest": last,
                "age_hours": None if age_h is None else round(age_h, 1),
                "stale": stale,
                "recurring": recurring,
                "internal": internal,
                "owner": fm.get("owner", ""),
            })
    if fs_changed:
        _save_first_seen(first_seen)
    rows.sort(key=lambda r: (not r["stale"], not r["recurring"], r["id"]))
    return rows


def main() -> int:
    rows = roster()
    if "--json" in sys.argv:
        print(json.dumps({"crons": rows}, ensure_ascii=False))
        return 0
    date = dt.datetime.now(KST).strftime("%Y-%m-%d")
    print(f"## 🗂 크론 명부 ({date})\n")
    if not rows:
        print("- 등록된 크론 없음")
        return 0
    for r in rows:
        mark = "⚠️ " if r["stale"] else ""
        off = "" if r["enabled"] else " (중지됨)"
        if not r["recurring"]:
            print(f"- **{r['title'] or r['id']}** · {r['schedule']}{off} · 단발성")
            continue
        last = f"마지막 기록 {r['last_digest']}" if r["last_digest"] else "기록 없음"
        print(f"- {mark}**{r['title'] or r['id']}** · {r['schedule']}{off} · {last}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
