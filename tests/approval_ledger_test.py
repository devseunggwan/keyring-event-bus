#!/usr/bin/env python3
"""승인 실행 원장 회귀 — 승인됐는데 실행 안 된 일이 남지 않는지 (브로커 없이 돈다).

배경(2026-12-12): 승인은 디스코드 답으로 생기지만 '실행됐다'는 기록이 없어서, 콘솔
채팅이 갈리면 승인이 DB 에 open 인 채 12시간 멈췄다. 이 테스트는 원장 동작을 고정한다.

검증:
1) 승인 답이 착지하면 pending 에 잡힌다(유예 0).
2) done 으로 실행을 기록하면 pending 에서 빠진다.
3) 자동 실행 대상이 아닌 kind(delete·external-send)는 run 이 건드리지 않는다.
4) 아직 승인 안 된(open) 항목은 pending 에 안 들어간다.

실행: python3 tests/approval_ledger_test.py
"""
import os
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

TMP = tempfile.mkdtemp(prefix="approval-ledger-")
os.environ["APPROVAL_DB"] = os.path.join(TMP, "keyring.db")

import approval_gate as ag  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok   - {name}")
    else:
        print(f"FAIL - {name} {detail}")
        FAILS.append(name)


def fresh():
    c = ag.conn()
    c.execute("delete from approvals")
    c.commit()
    c.close()


def add(rid, kind, target, state, decision=None, answered=None):
    c = ag.conn()
    now = int(time.time())
    c.execute("insert or replace into approvals"
              "(request_id,kind,target,title,state,decision,created_at,answered_at) "
              "values(?,?,?,?,?,?,?,?)",
              (rid, kind, target, "t", state, decision, now - 100, answered))
    c.commit()
    c.close()


def main() -> int:
    ag.DB = os.environ["APPROVAL_DB"]

    fresh()
    add("r1", "merge", "PR-101", "answered", "승인", int(time.time()) - 60)
    add("r2", "merge", "PR-102", "open")
    add("r3", "delete", "/tmp/x", "answered", "승인", int(time.time()) - 60)

    items = ag.pending_executions(older_than_secs=0)
    ids = [i["request_id"] for i in items]
    check("1a 승인된 미실행 항목이 pending 에 잡힌다", "r1" in ids, str(ids))
    check("4a 아직 open 인 항목은 pending 에 안 들어간다", "r2" not in ids, str(ids))

    ag.mark_executed("merge", "PR-101", "merged: True")
    ids = [i["request_id"] for i in ag.pending_executions(older_than_secs=0)]
    check("2a done 기록 후 pending 에서 빠진다", "r1" not in ids, str(ids))

    # 자동 실행 제외 kind 는 run 이 skipped 로 돌려주고 아무것도 실행하지 않는다.
    rc = ag.do_run("r3")
    check("3a delete 는 자동 실행하지 않는다", rc == 0, f"rc={rc}")
    still = [i["request_id"] for i in ag.pending_executions(older_than_secs=0)]
    check("3b delete 는 사람 몫으로 남는다", "r3" in still, str(still))

    # 5) 재시도 한도: attempts 가 MAX_ATTEMPTS 에 닿으면 run 이 실행하지 않고 exhausted 로 돌려준다.
    add("r4", "merge", "PR-999", "answered", "승인", int(time.time()) - 60)
    c = ag.conn()
    c.execute("update approvals set attempts=? where request_id='r4'", (ag.MAX_ATTEMPTS,))
    c.commit(); c.close()
    rc = ag.do_run("r4")
    check("5a 한도에 닿은 승인은 자동 재시도를 멈춘다", rc == 0, f"rc={rc}")
    c = ag.conn()
    row = c.execute("select executed_at from approvals where request_id='r4'").fetchone()
    c.close()
    check("5b 중단된 승인은 미실행으로 남는다(사람이 처리)", row[0] is None, str(row))

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} check(s): {FAILS}")
        return 1
    print("ALL OK (approval ledger)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
