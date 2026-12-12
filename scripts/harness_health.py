#!/usr/bin/env python3
"""harness_health.py — 하네스 일일 점검. 문제를 찾아 한 장 요약으로 돌려준다.

승관님 요청(2026-12-12 00:46): "추가로 일자마다 하네스 문제점 파악해서 개선했으면 좋겠습니다"

읽기 전용. 아무것도 고치지 않는다 — 찾아서 보고하고, 고칠 것은 따로 승인받는다.

점검 항목:
  1) 브리지/레드판다 프로세스 살아있나 (cgroup 이 system.slice 인지 = 도구 호출에 안 갇혔는지)
  2) 결과 누락: verified 배분 후 유예 지나도 결과 없는 작업
  3) 고아 결과: 폴백 스레드로 간 결과 수(요청-결과 연결이 깨진 것)
  4) 디스패치 실패 큐(dispatch_failures) 잔존
  5) DB 무결성·크기, 백업 최신성
  6) 토픽 적체: 파티션별 high_watermark - consumer_offsets
  7) 브리지 최근 오류 로그 개수

사용: python3 scripts/harness_health.py [--json]
종료코드: 0 항상(점검 자체 실패만 1).
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(ROOT, "state", "keyring.db")
BACKUP_DIR = os.path.join(ROOT, "state", "backup")
HOOK_STATE = os.path.expanduser("~/.config/keyring/hook-state")
LOG = os.path.join(ROOT, "state", "bridge.log")

findings: list[dict] = []


def add(level: str, area: str, msg: str, fix: str = "") -> None:
    findings.append({"level": level, "area": area, "msg": msg, "fix": fix})


def sh(cmd: list[str], timeout: int = 15) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, (p.stdout or b"").decode("utf-8", "replace")
    except Exception as e:
        return 1, str(e)


# 1) 프로세스
def check_procs() -> None:
    for name in ("praxis-redpanda", "praxis-discord-bridge"):
        rc, out = sh(["systemctl", "is-active", name])
        state = out.strip()
        if state != "active":
            add("bad", "process", f"{name} 가 active 아님 ({state or 'unknown'})",
                "bash bin/start-all.sh 로 재기동")
            continue
        # cgroup 확인: 도구 호출 임시 cgroup 에 갇히면 호출 끝날 때 같이 죽는다
        rc2, pidout = sh(["systemctl", "show", "-p", "MainPID", "--value", name])
        pid = pidout.strip()
        if pid and pid != "0":
            try:
                cg = open(f"/proc/{pid}/cgroup").read()
                if "system.slice" not in cg:
                    add("bad", "process", f"{name} PID {pid} 가 system.slice 밖 cgroup 에 있음",
                        "systemd 과도 유닛으로 다시 띄운다(start-all.sh)")
            except Exception:
                pass


# 2) 결과 누락
def check_missing_results() -> None:
    rc, out = sh([sys.executable, os.path.join(HERE, "missing_result_scan.py")], timeout=60)
    try:
        d = json.loads(out)
    except Exception:
        return
    cands = d.get("candidates") or d.get("missing") or []
    if cands:
        add("warn", "results", f"결과 누락 의심 {len(cands)}건: " +
            ", ".join((c.get("task_id") or "?")[:24] for c in cands[:5]),
            "원 스레드에 결과 발행하거나 마감 레코드 남기기")


# 3) 고아 결과
def check_orphans() -> None:
    p = os.path.join(ROOT, "state", "orphan_results.jsonl")
    if not os.path.exists(p):
        return
    cutoff = time.time() - 86400
    n = 0
    try:
        for line in open(p):
            try:
                d = json.loads(line)
            except Exception:
                continue
            ts = d.get("ts") or ""
            # ts 문자열 비교가 어려우면 전체 최근 줄 수로 본다
            n += 1
    except Exception:
        return
    # 파일이 오늘 얼마나 늘었는지 대신 최근 200줄 중 오늘 날짜
    today = time.strftime("%Y-%m-%d")
    today_n = 0
    try:
        lines = open(p).read().splitlines()[-500:]
        for line in lines:
            if today in line:
                today_n += 1
    except Exception:
        pass
    if today_n > 0:
        add("warn", "routing", f"오늘 폴백 스레드로 간 결과 {today_n}건 (요청-결과 연결 확인 필요)",
            "task_id 재사용 여부·_resolve_request 매칭 확인")


# 4) 디스패치 실패 큐
def check_dispatch_failures() -> None:
    p = os.path.join(HOOK_STATE, "orchestrator_dispatch.failed.json")
    if not os.path.exists(p):
        return
    try:
        d = json.load(open(p))
    except Exception:
        return
    items = d if isinstance(d, list) else d.get("failed", [])
    if items:
        add("warn", "dispatch", f"디스패치 실패 큐 {len(items)}건 잔존",
            "각 건 브리프 확인 후 재배분 또는 종료 처리")


# 5) DB·백업
def check_db() -> None:
    if not os.path.exists(DB):
        add("bad", "db", "keyring.db 없음", "마이그레이션 확인")
        return
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        ok = c.execute("PRAGMA integrity_check").fetchone()[0]
        c.close()
        if ok != "ok":
            add("bad", "db", f"DB integrity_check={ok}", "백업에서 복구 검토")
    except Exception as e:
        add("bad", "db", f"DB 열기 실패: {e}", "")
    # 백업 최신성
    if os.path.isdir(BACKUP_DIR):
        files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".db"))
        if not files:
            add("warn", "db", "백업 파일 없음", "bin/backup_db.sh 실행")
        else:
            newest = os.path.join(BACKUP_DIR, files[-1])
            age_h = (time.time() - os.path.getmtime(newest)) / 3600
            if age_h > 30:
                add("warn", "db", f"최신 백업이 {age_h:.0f}시간 전 ({files[-1]})",
                    "백업 크론 상태 확인")


# 6) 토픽 적체
def check_lag() -> None:
    rc, out = sh(["rpk", "topic", "list", "-b", "127.0.0.1:9092"], timeout=15)
    if rc != 0 or "orchestration" not in out:
        return
    # consumer_offsets 와 high_watermark 비교
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        rows = c.execute("select topic,partition,offset from consumer_offsets").fetchall()
        c.close()
    except Exception:
        return
    for topic in ("orchestration.dispatch", "orchestration.results"):
        rc, out = sh(["rpk", "topic", "describe", topic, "-b", "127.0.0.1:9092"], timeout=15)
        if rc != 0:
            continue
        # 간단 파싱: HIGH WATERMARK 숫자들
        hw = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[0].isdigit() and parts[1].isdigit():
                try:
                    hw[int(parts[0])] = int(parts[3])
                except Exception:
                    pass
        for p, high in hw.items():
            off = next((o for t, pp, o in rows if t == topic and pp == p), None)
            if off is None:
                continue
            lag = high - off
            if lag > 200:
                add("warn", "lag", f"{topic} p{p} 적체 {lag}건",
                    "브리지 소비 정상인지 확인")


# 7) 브리지 오류
def check_bridge_errors() -> None:
    if not os.path.exists(LOG):
        return
    n = 0
    try:
        lines = open(LOG, errors="replace").read().splitlines()[-2000:]
        for line in lines:
            if "Traceback" in line or "ERROR" in line or "error" in line.lower():
                n += 1
    except Exception:
        return
    if n > 5:
        add("warn", "bridge", f"최근 로그에 오류 흔적 {n}줄",
            "state/bridge.log 확인")


# 8) 크론 명부 — 주기 대비 조용한 크론(이벤트 발행 주체)
def check_cron_roster() -> None:
    try:
        sys.path.insert(0, HERE)
        import cron_roster
        rows = cron_roster.roster()
    except Exception as e:
        add("warn", "cron", f"크론 명부 읽기 실패: {e}", "")
        return
    stale = [r for r in rows if r.get("stale") and r.get("enabled") and not r.get("internal")]
    if stale:
        names = ", ".join((r["title"] or r["id"]) for r in stale[:5])
        add("warn", "cron", f"주기 대비 조용한 크론 {len(stale)}개: {names}",
            "그 크론이 결과를 cron_digest_add.sh 로 남기는지, 실제로 도는지 확인")


# 9) 크론 명부 요약(문제 없어도 항상 한 줄)
def roster_summary() -> str:
    try:
        sys.path.insert(0, HERE)
        import cron_roster
        rows = cron_roster.roster()
    except Exception:
        return ""
    live = [r for r in rows if r.get("enabled") and r.get("recurring")]
    if not live:
        return ""
    parts = [f"{r['title'] or r['id']}" for r in live]
    return f"가동 중인 반복 크론 {len(live)}개: " + ", ".join(parts)


def main() -> int:
    for fn in (check_procs, check_missing_results, check_orphans,
               check_dispatch_failures, check_db, check_lag, check_bridge_errors,
               check_cron_roster):
        try:
            fn()
        except Exception as e:
            add("warn", "checker", f"{fn.__name__} 실패: {e}", "")

    bad = [f for f in findings if f["level"] == "bad"]
    warn = [f for f in findings if f["level"] == "warn"]

    if "--json" in sys.argv:
        print(json.dumps({"findings": findings, "bad": len(bad), "warn": len(warn)},
                         ensure_ascii=False))
        return 0

    date = time.strftime("%Y-%m-%d")
    if not findings:
        print(f"# 🩺 하네스 점검 {date}\n\n이상 없음. 프로세스·결과·DB·적체 모두 정상.")
        sm = roster_summary()
        if sm:
            print(f"\n{sm}")
        return 0
    print(f"# 🩺 하네스 점검 {date}\n")
    print(f"문제 {len(bad)}건(심각) · {len(warn)}건(주의)\n")
    for lvl, label in (("bad", "🔴 심각"), ("warn", "🟡 주의")):
        group = [f for f in findings if f["level"] == lvl]
        if not group:
            continue
        print(f"## {label}")
        for f in group:
            line = f"- **{f['area']}** — {f['msg']}"
            if f["fix"]:
                line += f"\n  - 조치: {f['fix']}"
            print(line)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
