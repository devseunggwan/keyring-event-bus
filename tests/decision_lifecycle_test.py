#!/usr/bin/env python3
"""결정 질문 수명주기 회귀 테스트 (브로커·디스코드 불필요).

tests/run.sh 가 이 파일을 돌린다. 판정은 scripts/decision_lifecycle.py 의
순수 함수만 쓴다 — 네트워크도 상태 파일도 건드리지 않는다.

커버:
  1) 마감 전 → none(무시)
  2) 마감 후 → 재알림 1회, 간격 전엔 none, 간격 지나면 2·3회
  3) 3회 소진 + 유예 지남 + 안전한 기본값(proceed) → finalize(proceed, auto)
  4) 되돌리기 어려운 결정(돈·배포) → 자동 적용 금지, hold 로만
  5) 스레드 삭제됨(thread_alive=False) → remind 대신 expire
  6) 기본값 없음/해석 불가 → hold
  7) 마감 문자열 파서(여러 형식)
"""
from __future__ import annotations

import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "decision_lifecycle", os.path.join(ROOT, "scripts", "decision_lifecycle.py"))
dl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dl)

_vspec = importlib.util.spec_from_file_location(
    "vocab", os.path.join(ROOT, "scripts", "vocab.py"))
db_vocab = importlib.util.module_from_spec(_vspec)
_vspec.loader.exec_module(db_vocab)

fails = 0


def check(name, got, want):
    global fails
    if got != want:
        print(f"FAIL {name}: got {got!r} want {want!r}")
        fails += 1
    else:
        print(f"ok   {name}")


NOW = dl.parse_deadline("2026-12-01")  # 마감(2027-01-01)보다 앞선 고정 기준 시각


def meta(deadline="", if_no="", title="질문", why="", recommended=None, facts=None, options=None):
    return {
        "answered": False, "cleaned": False, "title": title,
        "context": {"deadline": deadline, "if_no_decision": if_no,
                    "why": why, "recommended": recommended,
                    "facts": facts or [], "options": options or []},
    }


def run_reminders(m, start, step):
    """start 부터 step 간격으로 next_action 을 돌려 실제 remind 를 반영한다(브리지 흉내)."""
    log = []
    t = start
    for _ in range(40):
        act = dl.next_action(m, t, thread_alive=True)
        if act["action"] == "remind":
            lc = dl.lifecycle_of(m, t)
            lc["reminders_sent"] = act["n"]
            lc["last_reminder_at"] = int(t)
            m["lifecycle"] = lc
            log.append((t, "remind", act["n"]))
        elif act["action"] == "finalize":
            log.append((t, "finalize", act["apply"]))
            break
        elif act["action"] == "expire":
            log.append((t, "expire"))
            break
        t += step
    return log


# 1) 마감 전 무시 --------------------------------------------------------------
m = meta(deadline="2027-01-01 18:00", if_no="proceed")
check("1 마감 전 none", dl.next_action(m, NOW, thread_alive=True)["action"], "none")

# 2) 마감 후 재알림 1회 → 간격 대기 → 2·3회 -----------------------------------
m = meta(deadline="2027-01-01 18:00", if_no="proceed")
dl_ts = dl.parse_deadline("2027-01-01 18:00")
m["deadline_ts"] = dl_ts
log = run_reminders(m, dl_ts + 1, 3600)  # 1시간 간격으로 훑는다
reminds = [x for x in log if x[1] == "remind"]
check("2a 재알림 1회차", reminds[0][2], 1)
check("2b 재알림 총 3회", len(reminds), 3)
check("2c 재알림 후 기본값 적용", [x for x in log if x[1] == "finalize"][0][2], "proceed")

# 간격 안에서는 반복 안 함(첫 재알림 직후엔 none)
m = meta(deadline="2027-01-01 18:00", if_no="proceed")
m["deadline_ts"] = dl_ts
m["lifecycle"] = {"reminders_sent": 1, "last_reminder_at": dl_ts + 1,
                  "expired": False, "auto_applied": False, "finalized": False}
check("2d 간격 전 none",
      dl.next_action(m, dl_ts + 1 + 60, thread_alive=True)["action"], "none")
check("2e 간격 후 remind 2",
      dl.next_action(m, dl_ts + 1 + dl.REMINDER_INTERVAL_SECS, thread_alive=True)["n"], 2)

# 3) 3회 소진 + 유예 → proceed 자동 적용 --------------------------------------
m = meta(deadline="2027-01-01 18:00", if_no="proceed", recommended="B안")
m["deadline_ts"] = dl_ts
m["lifecycle"] = {"reminders_sent": 3, "last_reminder_at": dl_ts,
                  "expired": False, "auto_applied": False, "finalized": False}
act = dl.next_action(m, dl_ts + dl.FINAL_GRACE_SECS + 1, thread_alive=True)
check("3a 안전 기본값 proceed", (act["action"], act["apply"], act["auto"]),
      ("finalize", "proceed", True))
check("3b apply_label 권장안(버스 값 영어)", dl.apply_label("proceed", m), "proceed with recommended: B안")
check("3b-2 apply_label 화면 표시(한글)",
      db_vocab.display_auto_decision(dl.apply_label("proceed", m)), "권장안으로 진행: B안")

# 4) 되돌리기 어려운 결정은 hold 로만 -----------------------------------------
m = meta(deadline="2027-01-01 18:00", if_no="proceed",
         title="배포 승인", why="main 에 머지하고 배포합니다")
m["deadline_ts"] = dl_ts
m["lifecycle"] = {"reminders_sent": 3, "last_reminder_at": dl_ts,
                  "expired": False, "auto_applied": False, "finalized": False}
act = dl.next_action(m, dl_ts + dl.FINAL_GRACE_SECS + 1, thread_alive=True)
check("4a 위험 결정 hold", (act["action"], act["apply"], act["irreversible"]),
      ("finalize", "hold", True))
check("4b is_irreversible", dl.is_irreversible(m), True)

# 결제 키워드도 위험
m2 = meta(deadline="2027-01-01 18:00", if_no="abort", title="항공권 결제")
check("4c 결제도 위험", dl.is_irreversible(m2), True)

# 5) 스레드 삭제됨 → expire ---------------------------------------------------
m = meta(deadline="2027-01-01 18:00", if_no="proceed")
m["deadline_ts"] = dl_ts
act = dl.next_action(m, dl_ts + 1, thread_alive=False)
check("5 스레드 삭제 expire", act["action"], "expire")

# 6) 기본값 없음/해석 불가 → hold ---------------------------------------------
for val in ("", "알 수 없음", "그냥 둠"):
    m = meta(deadline="2027-01-01 18:00", if_no=val)
    m["deadline_ts"] = dl_ts
    m["lifecycle"] = {"reminders_sent": 3, "last_reminder_at": dl_ts,
                      "expired": False, "auto_applied": False, "finalized": False}
    act = dl.next_action(m, dl_ts + dl.FINAL_GRACE_SECS + 1, thread_alive=True)
    check(f"6 기본값 '{val}' → hold", (act["action"], act["apply"]),
          ("finalize", "hold"))

# abort 기본값(안전한 취소)은 자동 적용
m = meta(deadline="2027-01-01 18:00", if_no="abort", title="새 기능 제안")
m["deadline_ts"] = dl_ts
m["lifecycle"] = {"reminders_sent": 3, "last_reminder_at": dl_ts,
                  "expired": False, "auto_applied": False, "finalized": False}
act = dl.next_action(m, dl_ts + dl.FINAL_GRACE_SECS + 1, thread_alive=True)
check("6b abort 자동 적용", (act["action"], act["apply"], act["auto"]),
      ("finalize", "abort", True))

# 7) 마감 파서 ---------------------------------------------------------------
check("7a ISO 날짜+시각", dl.parse_deadline("2026-12-09 18:00"),
      dl.parse_deadline("2026-12-09 18:00"))
p1 = dl.parse_deadline("2026-12-09")
p2 = dl.parse_deadline("2026-12-09 23:59")
check("7b 날짜만 → 그날 23:59", p1, p2)
check("7c M/D 형식", dl.parse_deadline("12/9"), p1)
check("7d 한국어", dl.parse_deadline("12월 9일"), p1)
check("7e 빈 값 None", dl.parse_deadline(""), None)
check("7f 해석 불가 None", dl.parse_deadline("조만간"), None)

# answered/cleaned 질문은 손대지 않는다
m = meta(deadline="2027-01-01 18:00", if_no="proceed")
m["deadline_ts"] = dl_ts
m["answered"] = True
check("8 답한 질문 none", dl.next_action(m, dl_ts + 10**7, thread_alive=True)["action"], "none")

if fails:
    print(f"\n{fails} FAILED")
    sys.exit(1)
print("\nALL OK (decision_lifecycle)")
