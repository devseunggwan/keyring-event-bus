#!/usr/bin/env python3
"""publish-result 멱등성 게이트 회귀 테스트 (broker/discord 불필요).

다루는 변경(2026-12-12 승관님 "이렇게 앞으로 보내지마라"):
  - 같은 task_id 로 done 결과가 이미 발행됐으면 재발행을 막는다(순수 중복 done→done).
  - 상태가 바뀌는 재발행(이전 failed/needs_user → done, 또는 이번이 done 이 아님)은 통과.
  - 게이트 오류는 결과를 막지 않는다(항상 발행 쪽).
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
GUARD = os.path.join(ROOT, "scripts", "publish_result_guard.py")

pass_n = fail_n = 0


def check(name, expected, actual):
    global pass_n, fail_n
    if expected == actual:
        print(f"PASS | {name} | expected={expected} actual={actual}")
        pass_n += 1
    else:
        print(f"FAIL | {name} | expected={expected} actual={actual}")
        fail_n += 1


def _run(tmp, action, res):
    env = dict(os.environ)
    env["KEYRING_BUS_ROOT"] = tmp
    env["KEYRING_DB_PATH"] = os.path.join(tmp, "state", "keyring.db")
    r = subprocess.run([sys.executable, GUARD, action, json.dumps(res)],
                       capture_output=True, env=env)
    return r.returncode


def test_first_done_allowed():
    with tempfile.TemporaryDirectory() as tmp:
        rc = _run(tmp, "check", {"task_id": "req-A", "status": "done"})
        check("first done → allow (0)", 0, rc)


def test_duplicate_done_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        res = {"task_id": "req-B", "status": "done"}
        _run(tmp, "commit", res)
        rc = _run(tmp, "check", res)
        check("done→done duplicate → skip (10)", 10, rc)


def test_done_then_needs_user_allowed():
    with tempfile.TemporaryDirectory() as tmp:
        _run(tmp, "commit", {"task_id": "req-C", "status": "done"})
        rc = _run(tmp, "check", {"task_id": "req-C", "status": "needs_user"})
        check("done then needs_user → allow", 0, rc)


def test_failed_then_done_allowed():
    with tempfile.TemporaryDirectory() as tmp:
        _run(tmp, "commit", {"task_id": "req-D", "status": "failed"})
        rc = _run(tmp, "check", {"task_id": "req-D", "status": "done"})
        check("failed then done → allow (state changed)", 0, rc)


def test_needs_user_true_counts_as_needs_user():
    with tempfile.TemporaryDirectory() as tmp:
        _run(tmp, "commit", {"task_id": "req-E", "status": "done"})
        # needs_user:True 는 done 이 아니다 → 통과.
        rc = _run(tmp, "check", {"task_id": "req-E", "status": "done", "needs_user": True})
        check("needs_user:True not blocked as done dup", 0, rc)


def test_no_task_id_allowed():
    with tempfile.TemporaryDirectory() as tmp:
        rc = _run(tmp, "check", {"status": "done"})
        check("no task_id → allow", 0, rc)


def test_db_ledger_duplicate_blocked():
    """게이트 도입 전 발행분(DB 원장만 있음)도 중복으로 잡는다."""
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "state"), exist_ok=True)
        env = dict(os.environ)
        env["KEYRING_BUS_ROOT"] = tmp
        env["KEYRING_DB_PATH"] = os.path.join(tmp, "state", "keyring.db")
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        # DB 에 done 결과를 직접 착지시킨다.
        code = (
            "import os,sys;sys.path.insert(0,os.environ['ROOT']+'/scripts');"
            "import state_db;c=state_db.init_db();"
            "state_db.add_result(c,'req-F','0',5,status='done',summary='x');c.close()"
        )
        subprocess.run([sys.executable, "-c", code], env=dict(env, ROOT=ROOT), check=True)
        r = subprocess.run([sys.executable, GUARD, "check",
                            json.dumps({"task_id": "req-F", "status": "done"})],
                           capture_output=True, env=env)
        check("db ledger done → duplicate skip (10)", 10, r.returncode)



def test_same_task_changed_summary_republished():
    """같은 task_id 라도 요약이 바뀌면(작업자가 내용 고쳐 재발행) 통과해야 한다."""
    with tempfile.TemporaryDirectory() as tmp:
        _run(tmp, "commit", {"task_id": "req-G", "status": "done", "summary": "first"})
        rc = _run(tmp, "check", {"task_id": "req-G", "status": "done", "summary": "second"})
        check("done with changed summary → allow (0)", 0, rc)


def test_identical_done_still_blocked_after_change():
    """내용이 바뀌어 통과한 뒤, 그 새 내용이 또 중복이면 다시 막힌다."""
    with tempfile.TemporaryDirectory() as tmp:
        r1 = {"task_id": "req-H", "status": "done", "summary": "v1"}
        r2 = {"task_id": "req-H", "status": "done", "summary": "v2"}
        _run(tmp, "commit", r1)
        _run(tmp, "commit", r2)   # v2 로 갱신
        rc = _run(tmp, "check", r2)
        check("identical v2 done → skip (10)", 10, rc)



test_first_done_allowed()
test_duplicate_done_blocked()
test_done_then_needs_user_allowed()
test_failed_then_done_allowed()
test_needs_user_true_counts_as_needs_user()
test_no_task_id_allowed()
test_db_ledger_duplicate_blocked()
test_same_task_changed_summary_republished()
test_identical_done_still_blocked_after_change()

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
