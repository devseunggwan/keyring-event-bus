#!/usr/bin/env python3
"""결과 착지 원장(results)·소비자 오프셋 DB 회귀 — broker/discord 불필요.

승관님 2026-12-12 설계 ④: "DB INSERT 가 성공해야만 오프셋을 전진시켜라.
전달 실패해도 DB 에 남아 재시도 가능." 이 테스트는 그 순서를 고정한다:

  ① DB INSERT 실패 시 오프셋이 전진하지 않는다(파티션 멈춤).
  ② 정상 착지 → 전달 성공 시 results.delivered_at 이 채워지고 오프셋이 전진한다.
  ③ 전달 실패(5xx) 후에도 results 행이 남아(delivered_at NULL) 재시도 소스가 된다.
  ④ (partition,offset) PK 로 재처리해도 results 행이 중복되지 않는다.
  ⑤ consumer_offsets DB 읽기/쓰기·이관(max) 동작.
"""
import importlib.util
import os
import sys
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
try:
    import websockets  # noqa: F401
except ModuleNotFoundError:
    _ws = types.ModuleType("websockets")
    _wsa = types.ModuleType("websockets.asyncio")
    _wsc = types.ModuleType("websockets.asyncio.client")
    _wsc.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stub"))
    _wsa.client = _wsc
    _ws.asyncio = _wsa
    sys.modules.setdefault("websockets", _ws)
    sys.modules.setdefault("websockets.asyncio", _wsa)
    sys.modules.setdefault("websockets.asyncio.client", _wsc)

spec = importlib.util.spec_from_file_location("db", os.path.join(ROOT, "scripts", "discord_bridge.py"))
db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)

sys.path.insert(0, os.path.join(ROOT, "scripts"))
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


def fresh_db():
    import tempfile
    d = tempfile.mkdtemp()
    return state_db.init_db(path=os.path.join(d, "k.db"))


def run_sync(state, results, ledger, api_impl):
    """_reply_result_sync 1회. RESULT_LEDGER 를 주입하고 api/consume 을 스텁."""
    def fake_consume_new(topic, offsets):
        return [{"partition": 0, "offset": i, "parsed": r} for i, r in enumerate(results)]

    _o = (db.consume_new, db.api, db.save_state, db.produce, db.RESULT_LEDGER)
    db.consume_new = fake_consume_new
    db.api = api_impl
    db.save_state = lambda s: None
    db.produce = lambda t, p: True
    db.RESULT_LEDGER = ledger
    try:
        db._reply_result_sync(state)
    finally:
        db.consume_new, db.api, db.save_state, db.produce, db.RESULT_LEDGER = _o
    return state


def api_ok(method, path, body=None):
    if method == "POST" and path.endswith("/threads"):
        return 201, {"id": "TH-1"}
    if method == "POST" and path.endswith("/messages"):
        return 200, {"id": "m-1"}
    if method == "PATCH":
        return 200, {}
    if method == "GET":
        return 200, {"id": path.rsplit("/", 1)[-1]}
    return 200, {}


def base_state():
    return {"requests": {}, "questions": {}, "result_offsets": {}, "replied_results": [],
            "result_msgs": {}, "result_threads": {}, "orphan_threads": {},
            "channel_id": "PARENT"}


def test_insert_failure_blocks_offset():
    conn = fresh_db()
    orig_add = state_db.add_result

    def boom(*a, **k):
        raise RuntimeError("db down")
    state_db.add_result = boom
    try:
        st = base_state()
        run_sync(st, [{"task_id": "req-x", "status": "done", "summary": "s"}], conn, api_ok)
        off = st["result_offsets"].get("0")
    finally:
        state_db.add_result = orig_add
        conn.close()
    check("① DB INSERT 실패 → 오프셋 미전진", None, off)


def test_land_then_deliver_marks():
    conn = fresh_db()
    st = base_state()
    run_sync(st, [{"task_id": "req-y", "status": "done", "summary": "s"}], conn, api_ok)
    off = st["result_offsets"].get("0")
    row = conn.execute('SELECT delivered_at FROM results WHERE partition="0" AND "offset"=0').fetchone()
    conn.close()
    check("② 착지+전달 → 오프셋 전진", 1, off)
    check("② 전달 완료 표시(delivered_at)", True, bool(row and row["delivered_at"]))


def test_delivery_fail_keeps_row():
    conn = fresh_db()

    def api_fail(method, path, body=None):
        if method == "POST" and path.endswith("/threads"):
            return 201, {"id": "TH-1"}
        if method == "POST" and path.endswith("/messages"):
            return 500, {"message": "server error"}
        if method == "GET":
            return 200, {"id": "x"}
        return 200, {}

    st = base_state()
    run_sync(st, [{"task_id": "req-z", "status": "done", "summary": "s"}], conn, api_fail)
    off = st["result_offsets"].get("0")
    row = conn.execute('SELECT delivered_at FROM results WHERE partition="0" AND "offset"=0').fetchone()
    undelivered = len(state_db.undelivered_results(conn))
    conn.close()
    check("③ 전달 실패 → 오프셋 미전진(재시도)", None, off)
    check("③ results 행은 남음(delivered_at NULL)", True, bool(row and row["delivered_at"] is None))
    check("③ undelivered_results 에 포함", 1, undelivered)


def test_no_duplicate_rows_on_reprocess():
    conn = fresh_db()
    st = base_state()
    # 같은 레코드를 두 번 처리(오프셋 리셋으로 재처리 흉내)
    run_sync(st, [{"task_id": "req-d", "status": "done", "summary": "s"}], conn, api_ok)
    st["result_offsets"] = {}
    run_sync(st, [{"task_id": "req-d", "status": "done", "summary": "s"}], conn, api_ok)
    n = conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]
    conn.close()
    check("④ 재처리해도 results 행 1개(멱등)", 1, n)


def test_consumer_offsets_and_adopt():
    conn = fresh_db()
    state_db.set_consumer_offset(conn, "bridge", "orchestration.results", "0", 10)
    got = state_db.get_consumer_offset(conn, "bridge", "orchestration.results", "0")
    # adopt: JSON 이 더 크면 max 로 통일
    db.RESULT_LEDGER = conn
    try:
        st = {"result_offsets": {"0": 25}}
        db._adopt_consumer_offsets(st)
        after_db = state_db.get_consumer_offset(conn, "bridge", "orchestration.results", "0")
        after_json = st["result_offsets"]["0"]
    finally:
        db.RESULT_LEDGER = None
    conn.close()
    check("⑤ consumer_offsets 읽기", 10, got)
    check("⑤ adopt: JSON(25)이 더 크면 DB 도 25", 25, after_db)
    check("⑤ adopt: JSON 유지", 25, after_json)


def test_replay_undelivered():
    """토픽 만료로 오프셋이 지나버린 미전달 결과를 DB 에서 재전달한다."""
    conn = fresh_db()
    # 착지했지만 미전달(delivered_at NULL)인 행을 직접 넣는다.
    state_db.add_result(conn, "req-replay", "0", 3, status="done", summary="재생 대상")
    db.RESULT_LEDGER = conn
    posted = []

    def api_cap(method, path, body=None):
        if method == "POST" and path.endswith("/threads"):
            return 201, {"id": "TH-R"}
        if method == "POST" and path.endswith("/messages"):
            posted.append(body)
            return 200, {"id": "m-r"}
        if method == "PATCH":
            return 200, {}
        if method == "GET":
            return 200, {"id": "x"}
        return 200, {}

    st = base_state()
    st["result_offsets"] = {"0": 5}  # 오프셋이 이미 3을 지나버림(토픽 만료 상황)
    _o = (db.api, db.save_state)
    db.api = api_cap
    db.save_state = lambda s: None
    try:
        db._replay_undelivered(st)
    finally:
        db.api, db.save_state = _o
        db.RESULT_LEDGER = None
    row = conn.execute('SELECT delivered_at FROM results WHERE partition="0" AND "offset"=3').fetchone()
    conn.close()
    check("⑥ 재생: 미전달 결과 재게시됨", True, len(posted) > 0)
    check("⑥ 재생 후 delivered_at 채워짐", True, bool(row and row["delivered_at"]))


def main():
    test_insert_failure_blocks_offset()
    test_land_then_deliver_marks()
    test_delivery_fail_keeps_row()
    test_no_duplicate_rows_on_reprocess()
    test_consumer_offsets_and_adopt()
    test_replay_undelivered()
    print("----")
    print(f"RESULT: pass={pass_n} fail={fail_n}")
    sys.exit(0 if fail_n == 0 else 1)


if __name__ == "__main__":
    main()
