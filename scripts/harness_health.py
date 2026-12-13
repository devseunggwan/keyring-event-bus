#!/usr/bin/env python3
"""harness_health.py — 하네스 일일 점검. 문제를 찾아 한 장 요약으로 돌려준다.

승관님 요청(2026-12-12 00:46): "추가로 일자마다 하네스 문제점 파악해서 개선했으면 좋겠습니다"

고치지 않는다 — 찾아서 보고하고, 고칠 것은 따로 승인받는다.
단, 부르는 도구 가운데 일부는 자기 상태를 남긴다(결과 누락 스캐너의 스냅샷·스로틀 기록,
크론 명부의 첫 관측 시각). 그것은 점검의 부산물이고 하네스 동작을 바꾸지 않는다.

점검 항목:
  1) 브리지/레드판다 프로세스 살아있나 (cgroup 이 system.slice 인지 = 도구 호출에 안 갇혔는지)
  2) 결과 누락: verified 배분 후 유예 지나도 결과 없는 작업
  3) 고아 결과: 폴백 스레드로 간 결과 수(요청-결과 연결이 깨진 것)
  4) 디스패치 실패 큐(dispatch_failures) 잔존
  5) DB 무결성·크기, 백업 최신성
  6) 토픽 적체: 파티션별 high_watermark - consumer_offsets
  7) 브리지 최근 오류 로그 개수

사용: python3 scripts/harness_health.py [--json]
종료코드: 0 정상(문제를 찾아도 0 — 보고가 목적), 1 점검 자체가 실패했을 때.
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
HOOK_STATE = (os.environ.get("KEYRING_HOOK_STATE") or os.environ.get("HATCH_HOOK_STATE_DIR")
              or os.path.expanduser("~/.config/keyring/hook-state"))
LOG = os.path.join(ROOT, "logs", "discord_bridge.log")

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
    # 스크립트는 사람이 읽는 텍스트를 찍는다. 기계 판독은 그것이 쓰는 스냅샷 JSON 을 읽는다.
    snap = os.path.join(os.environ.get("MISSING_RESULT_STATE_DIR") or
                        os.path.join(ROOT, "state"), "missing_results.json")
    try:
        d = json.load(open(snap))
    except Exception:
        if rc != 0:
            add("warn", "results", f"결과 누락 점검 실행 실패 rc={rc}", "missing_result_scan.py 직접 실행")
        return
    cands = d.get("missing") or d.get("candidates") or []
    if cands:
        add("warn", "results", f"결과 누락 의심 {len(cands)}건: " +
            ", ".join((c.get("task_id") or "?")[:24] for c in cands[:5]),
            "원 스레드에 결과 발행하거나 마감 레코드 남기기")


# 3) 고아 결과
def _has_meaningful_result(rec: dict) -> bool:
    """결과 본문에 실제로 쓸 내용이 있는지. 빈 문자열·None 만 있으면 잡음이다."""
    res = rec.get("result")
    if isinstance(res, dict):
        return any(v not in (None, "", [], {}) for v in res.values())
    return bool(res)


def check_orphans() -> None:
    p = os.path.join(ROOT, "state", "orphan_results.jsonl")
    if not os.path.exists(p):
        return
    cutoff = time.time() - 86400
    # 레코드의 ts(epoch 초)로 오늘 것을 센다. 본문 문자열에 날짜가 있는지로 보면
    # 오늘 쓴 레코드를 놓치고, 오래된 레코드가 오늘 날짜를 언급하면 잘못 센다.
    today_n = 0
    try:
        lines = open(p, errors="replace").read().splitlines()[-500:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                ts = float(rec.get("ts") or 0)
            except Exception:
                continue
            if ts < cutoff:
                continue
            # 테스트·e2e·프로브 결과는 정상 폐기 대상이다(레포 규칙). 하네스 경보에서 뺀다.
            tid = str(rec.get("task_id") or "")
            if tid.startswith(("test-", "e2e-", "probe-", "smoke-", "audit-", "verify-")):
                continue
            # task_id 도 결과 본문도 없는 빈 레코드는 라우팅 실패가 아니라 잡음이다.
            # 키가 있는 것만으로 통과시키면 {"task_id": "", "status": null, "summary": null}
            # 같은 빈 껍데기 레코드가 경보로 잡힌다 — 값이 모두 비었는지로 판단한다.
            if not tid and not _has_meaningful_result(rec):
                continue
            today_n += 1
    except Exception:
        pass
    if today_n > 0:
        add("warn", "routing", f"오늘 요청 매칭에 실패해 버려진 결과 {today_n}건 (요청-결과 연결 확인 필요)",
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
    if not os.path.isdir(BACKUP_DIR):
        add("warn", "db", "백업 디렉터리가 없다", "bin/backup_db.sh 실행")
    else:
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
    rc, out = sh(["rpk", "topic", "list"], timeout=15)
    if rc != 0 or "orchestration" not in out:
        add("warn", "lag", "토픽 목록을 읽지 못해 적체를 확인하지 못했다", "rpk 연결 확인")
        return
    # consumer_offsets 와 high_watermark 비교
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        rows = c.execute("select topic,partition,offset from consumer_offsets").fetchall()
        c.close()
    except Exception:
        return
    for topic in ("orchestration.dispatch", "orchestration.results"):
        rc, out = sh(["rpk", "topic", "describe", topic, "-a"], timeout=15)
        if rc != 0:
            continue
        # 간단 파싱: HIGH WATERMARK 숫자들
        hw = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[0].isdigit() and parts[1].isdigit():
                try:
                    hw[str(parts[0])] = int(parts[3])
                except Exception:
                    pass
        for p, high in hw.items():
            off = next((o for t, pp, o in rows if t == topic and str(pp) == str(p)), None)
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
            "logs/discord_bridge.log 확인")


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


# 9) 승인 실행 원장: 승인됐는데 실행 안 된 항목(대화가 없어도 여기서 잡힌다)
def check_pending_approvals() -> None:
    try:
        sys.path.insert(0, HERE)
        import approval_gate
        items = approval_gate.pending_executions(older_than_secs=600)
        max_attempts = approval_gate.MAX_ATTEMPTS
    except Exception as e:
        add("warn", "approval", f"승인 원장 조회 실패: {e}", "")
        return
    if not items:
        return
    for it in items[:5]:
        mins = int(it.get("age_min") or 0)
        # 세 경우를 갈라 말한다. ① 실행기가 재시도를 포기했다(한도 소진) ② 외부 요인으로 막혀
        # 사람이 풀어야 한다(리뷰·브랜치 보호) ③ 아직 실행기가 돌 차례다. '막혔다'와 '재시도를
        # 멈췄다'를 같은 문구로 뭉뚱그리면 실행기가 잠든 것처럼 읽힌다(2026-12-13 지적).
        err = (it.get("last_error") or "")
        attempts = int(it.get("attempts") or 0)
        reason = err.split("|")[0].strip() or "자동 실행 불가"
        # '재시도를 포기했다'는 판단은 **시도 횟수**로만 한다. last_error 문자열로 판단하면
        # note --append 로 같은 낱말이 붙은 것도 한도 소진처럼 보고된다(2026-12-13 지적).
        if attempts >= max_attempts:
            add("warn", "approval",
                f"승인났지만 자동 실행이 멈춤: {it['kind']} {it['target']} — {reason}",
                f"실행기가 재시도를 포기했다({attempts}/{max_attempts}회). 사람이 풀어 줘야 한다")
            continue
        if "blocked" in err or "awaiting" in err:
            add("warn", "approval",
                f"승인났지만 실행이 막힘: {it['kind']} {it['target']} — {reason}",
                f"사람이 풀어 줘야 한다(리뷰·브랜치 보호 등). 실행기는 다음 회에 다시 시도한다({attempts}/{max_attempts})")
            continue
        add("warn", "approval",
            f"승인됐는데 {mins}분째 실행 안 됨: {it['kind']} {it['target']} ({it['decision']})",
            "approval_executor.py 가 자동 실행한다(merge/deploy). delete·external-send 는 사람이 처리")


# 10) 크론 명부 요약(문제 없어도 항상 한 줄)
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
    checker_failed = False
    for fn in (check_procs, check_missing_results, check_orphans,
               check_dispatch_failures, check_db, check_lag, check_bridge_errors,
               check_cron_roster, check_pending_approvals):
        try:
            fn()
        except Exception as e:
            checker_failed = True
            add("warn", "checker", f"{fn.__name__} 실패: {e}", "")

    bad = [f for f in findings if f["level"] == "bad"]
    warn = [f for f in findings if f["level"] == "warn"]

    if "--json" in sys.argv:
        print(json.dumps({"findings": findings, "bad": len(bad), "warn": len(warn),
                          "checker_failed": checker_failed}, ensure_ascii=False))
        return 1 if checker_failed else 0

    # 날짜는 승관님 시간대(Asia/Seoul) 기준이다. UTC 로 찍으면 KST 아침 실행이 전날로 보인다.
    try:
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo
        date = _dt.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")
    except Exception:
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
