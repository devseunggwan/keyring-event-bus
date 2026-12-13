#!/usr/bin/env python3
"""keyring.db(state_db) 회귀 테스트 — 동시 쓰기·락 만료·멱등 재발행·마이그레이션.

승관님 2026-12-12: "db를 만들고 너네끼리 상태를 공유하고 락을 만드는 구조".
여기서 검증:
  ① 동시 쓰기 2프로세스에서 tasks 유실 0
  ② 락은 살아있는 동안 못 잡고, 만료되면 뺏는다
  ③ results (partition,offset) PK 로 publish-result 멱등(중복 무시)
  ④ tasks status 병합: 뒤에 status 없는 줄이 와도 이전 status 유지
  ⑤ migrate_state_to_db 가 dispatched.jsonl+bridge 를 멱등 임포트하고 검증 통과
"""
import json
import multiprocessing as mp
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)
import state_db  # noqa: E402

pass_n = fail_n = 0


def check(name, expected, actual):
    global pass_n, fail_n
    if expected == actual:
        print(f"PASS | {name} | expected={expected} actual={actual}")
        pass_n += 1
    else:
        print(f"FAIL | {name} | expected={expected} actual={actual}")
        fail_n += 1


def _worker_write(dbpath, wid, n):
    conn = state_db.init_db(path=dbpath)
    for i in range(n):
        state_db.upsert_task(conn, {"task_id": f"w{wid}-t{i}", "chat_id": f"c{wid}",
                                    "status": "dispatched"})
    conn.close()


def test_concurrent_writes():
    d = tempfile.mkdtemp()
    dbpath = os.path.join(d, "k.db")
    state_db.init_db(path=dbpath).close()
    procs = [mp.Process(target=_worker_write, args=(dbpath, w, 40)) for w in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
    conn = state_db.init_db(path=dbpath)
    n = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    conn.close()
    check("① 동시 쓰기 2프로세스 × 40 → 80행 유실 0", 80, n)


def test_lock_expiry():
    d = tempfile.mkdtemp()
    conn = state_db.init_db(path=os.path.join(d, "k.db"))
    ok1 = state_db.acquire_lock(conn, "L", "p1", ttl_secs=0.1)
    ok2 = state_db.acquire_lock(conn, "L", "p2", ttl_secs=0.1)  # 살아있음 → 실패
    time.sleep(0.15)
    ok3 = state_db.acquire_lock(conn, "L", "p2", ttl_secs=10)  # 만료 → 뺏음
    conn.close()
    check("② 락 최초 획득", True, ok1)
    check("② 살아있는 락 재획득 실패", False, ok2)
    check("② 만료 후 재획득 성공", True, ok3)


def test_result_idempotent():
    d = tempfile.mkdtemp()
    conn = state_db.init_db(path=os.path.join(d, "k.db"))
    a = state_db.add_result(conn, "req-Z", "0", 5, "done", "s")
    b = state_db.add_result(conn, "req-Z", "0", 5, "done", "s")  # 중복
    n = conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]
    conn.close()
    check("③ 첫 결과 삽입 True", True, a)
    check("③ 중복 결과 삽입 False(멱등)", False, b)
    check("③ results 행 1개", 1, n)


def test_result_detail_column():
    """#59: results 원장이 detail(긴 보고)을 함께 저장·복원한다."""
    d = tempfile.mkdtemp()
    conn = state_db.init_db(path=os.path.join(d, "k.db"))
    state_db.add_result(conn, "req-DET", "0", 9, status="done", summary="요약",
                        detail="상세 본문", received_at="2026-12-13T00:00:00+0900")
    row = conn.execute('SELECT summary, detail FROM results WHERE "offset"=9').fetchone()
    rows = state_db.undelivered_results(conn)
    got = [r for r in rows if r.get("offset") == 9]
    conn.close()
    check("#59 detail 저장", "상세 본문", row["detail"] if row else None)
    check("#59 undelivered_results 에 detail 포함", "상세 본문",
          got[0]["detail"] if got else None)


def test_status_merge_keeps_previous():
    d = tempfile.mkdtemp()
    conn = state_db.init_db(path=os.path.join(d, "k.db"))
    state_db.upsert_task(conn, {"task_id": "T", "status": "dispatched"})
    state_db.upsert_task(conn, {"task_id": "T", "status": ""})  # status 없는 줄
    got = state_db.get_task(conn, "T")["status"]
    state_db.upsert_task(conn, {"task_id": "T", "status": "answered-in-console"})
    got2 = state_db.get_task(conn, "T")["status"]
    conn.close()
    check("④ 빈 status 는 이전 값 유지", "dispatched", got)
    check("④ 종료 status 로 갱신", "answered-in-console", got2)


def test_migration_idempotent():
    d = tempfile.mkdtemp()
    # 최소 dispatched.jsonl + bridge json
    with open(os.path.join(d, "dispatched.jsonl"), "w") as f:
        f.write(json.dumps({"task_id": "req-M1", "chat_id": "ch", "dispatched_at": "x"}) + "\n")
        f.write(json.dumps({"task_id": "req-M1", "status": "closed"}) + "\n")
    bridge = {"seq": 3, "channel_id": "c", "questions": {"q1": {"title": "t"}},
              "requests": {"req-M1": {"channel_id": "c"}}, "result_offsets": {"0": 5},
              "replied_results": ["req-M1"], "thread_parents": {"th": "req-M1"}}
    with open(os.path.join(d, "discord_bridge.json"), "w") as f:
        json.dump(bridge, f)
    db = os.path.join(d, "keyring.db")
    env = dict(os.environ, KEYRING_DB_PATH=db, KEYRING_BUS_ROOT=d)
    r1 = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "migrate_state_to_db.py"),
                         "--state", d, "--db", db], capture_output=True, text=True, env=env)
    r2 = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "migrate_state_to_db.py"),
                         "--state", d, "--db", db], capture_output=True, text=True, env=env)
    check("⑤ 마이그레이션 1회 OK", 0, r1.returncode)
    check("⑤ 마이그레이션 2회(멱등) OK", 0, r2.returncode)
    conn = state_db.init_db(path=db)
    task = state_db.get_task(conn, "req-M1")
    bq = (state_db.load_bridge_state(conn) or {}).get("questions", {})
    nreq = conn.execute("SELECT COUNT(*) FROM discord_requests").fetchone()[0]
    conn.close()
    check("⑤ task 임포트(status 병합=closed)", "closed", task["status"] if task else None)
    check("⑤ bridge questions 임포트", True, "q1" in bq)
    check("⑤ request 임포트", 1, nreq)


def main():
    test_concurrent_writes()
    test_lock_expiry()
    test_result_idempotent()
    test_result_detail_column()
    test_status_merge_keeps_previous()
    test_migration_idempotent()
    print("----")
    print(f"RESULT: pass={pass_n} fail={fail_n}")
    sys.exit(0 if fail_n == 0 else 1)


if __name__ == "__main__":
    main()
