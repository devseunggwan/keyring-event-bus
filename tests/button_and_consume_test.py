#!/usr/bin/env python3
"""버튼·consume 회귀 테스트 (broker/discord 불필요).

다루는 결함:
  A. consume_new: 비-JSON 레코드 하나가 결과 답장 전체를 막던 문제(2026-12-07 사고).
     파싱 실패 레코드는 parsed=None 으로 돌려주고, **뒤 레코드는 계속** 처리되며
     호출한 쪽이 오프셋을 전진시켜 브리지가 멈추지 않아야 한다.
  B. parse_res_cid: 확인 버튼 custom_id `res:<partition>:<offset>` 파싱.
  C. 버튼이 살아있게: 결정 질문 결과(확인 버튼)는 질문 스레드가 아니라 **부모 채널**에
     올라가야 한다(질문 스레드는 5분 뒤 삭제되어 버튼이 함께 사라짐). 스레드 cleanup_due
     규칙은 그대로 유지된다.
  D. 비-JSON 레코드가 결과 스트림에 섞여도 그 뒤 정상 결과가 답장된다(_reply_result_sync).
"""
import importlib.util
import os
import sys
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

try:  # pragma: no cover
    import websockets  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover
    _ws = types.ModuleType("websockets")
    _ws_asyncio = types.ModuleType("websockets.asyncio")
    _ws_client = types.ModuleType("websockets.asyncio.client")

    def _connect(*_a, **_k):
        raise RuntimeError("websockets stub: gateway connect is not used in this test")

    _ws_client.connect = _connect
    _ws_asyncio.client = _ws_client
    _ws.asyncio = _ws_asyncio
    sys.modules.setdefault("websockets", _ws)
    sys.modules.setdefault("websockets.asyncio", _ws_asyncio)
    sys.modules.setdefault("websockets.asyncio.client", _ws_client)

spec = importlib.util.spec_from_file_location("db", os.path.join(ROOT, "scripts", "discord_bridge.py"))
db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)

pass_n = fail_n = 0


def check(name, expected, actual):
    global pass_n, fail_n
    if expected == actual:
        print(f"PASS | {name} | expected={expected} actual={actual}")
        pass_n += 1
    else:
        print(f"FAIL | {name} | expected={expected} actual={actual}")
        fail_n += 1


_orig_partition_hw = db.partition_hw
_orig_subprocess_run = db.subprocess.run
_orig_api = db.api
_orig_save = db.save_state
_orig_consume_new = db.consume_new
_orig_time = db.time.time


# ---- A. consume_new: 비-JSON 레코드 skip + 뒤 레코드 계속 ----
class _FakeProc:
    def __init__(self, stdout):
        self.stdout = stdout.encode()


def test_consume_new_skips_bad_json():
    # rpk topic consume --format json 은 레코드마다 {value, offset, partition} 객체를 낸다.
    # value 가 비-JSON 문자열인 레코드 1개 + 정상 JSON 레코드 1개.
    payload = (
        '{"topic":"t","partition":0,"offset":55,"value":"req-1579273545815560334-followup"}\n'
        '{"topic":"t","partition":0,"offset":56,"value":"{\\"task_id\\":\\"req-ok\\",\\"status\\":\\"done\\"}"}\n'
    )
    db.partition_hw = lambda topic: {"0": 57}
    db.subprocess.run = lambda *a, **k: _FakeProc(payload)
    try:
        recs = db.consume_new("orchestration.results", {"0": 55})
    finally:
        db.partition_hw = _orig_partition_hw
        db.subprocess.run = _orig_subprocess_run
    check("A returns both records (bad one not dropped)", 2, len(recs))
    check("A bad record parsed is None", None, recs[0].get("parsed"))
    check("A bad record flagged", True, recs[0].get("_bad_json"))
    check("A good record parsed", "req-ok", (recs[1].get("parsed") or {}).get("task_id"))


# ---- B. parse_res_cid ----
check("B parse res:0:62", ("0", 62), db.parse_res_cid("res:0:62"))
check("B parse res:2:53", ("2", 53), db.parse_res_cid("res:2:53"))
check("B non-res returns None", None, db.parse_res_cid("kr:ans:1"))
check("B malformed offset returns None", None, db.parse_res_cid("res:0:abc"))
check("B wrong arity returns None", None, db.parse_res_cid("res:0"))
check("B empty returns None", None, db.parse_res_cid(""))


# ---- helper: _reply_result_sync 스텁 실행 ----
def stub_reply(state, results, now):
    posts = []

    def fake_consume_new(topic, offsets):
        recs = []
        for i, r in enumerate(results):
            # r=None 이면 비-JSON 레코드(parsed None)를 흉내낸다.
            if r is None:
                recs.append({"partition": 0, "offset": i, "parsed": None, "_bad_json": True})
            else:
                recs.append({"partition": 0, "offset": i, "parsed": r})
        return recs

    def fake_api(method, path, body=None):
        if method == "POST" and path.startswith("/channels/"):
            posts.append({"path": path, "body": body})
            return 200, {"id": "posted-msg"}
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    db.consume_new = fake_consume_new
    db.api = fake_api
    db.save_state = lambda s: None
    db.time.time = lambda: now
    try:
        db._reply_result_sync(state)
    finally:
        db.consume_new = _orig_consume_new
        db.api = _orig_api
        db.save_state = _orig_save
        db.time.time = _orig_time
    return posts, state


NOW = 1_800_000_000

# ---- C. 결정 질문 결과는 부모 채널로 (버튼이 살아남게) ----
stateC = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "channel_id": "PARENT-CH",
          "questions": {"req-q": {
              "task_id": "req-q", "thread_id": "t-thread", "parent_id": "PARENT-CH",
              "channel_id": "t-thread", "message_id": "q1", "num": 1,
              "title": "질문", "answered": True, "cleaned": False,
              "result_pending": True, "hold_until": NOW + 1800}}}
posts, stateC = stub_reply(stateC, [{"task_id": "req-q", "status": "done", "summary": "완료"}], NOW)
target = posts[0]["path"].split("/channels/")[1].split("/messages")[0] if posts else None
# 승관님 2026-12-11 지시: 결과는 **스레드**에 넣는다(부모 직행 아님).
check("C result posted to question thread", "t-thread", target)
q = stateC["questions"]["req-q"]
# 결과 직후엔 열어 두고, THREAD_CLEANUP_SECS 뒤 cleanup_threads 가 아카이브(삭제 아님).
check("C cleanup_due set for later archive", NOW + db.THREAD_CLEANUP_SECS, q.get("cleanup_due"))
check("C result_pending cleared", False, q.get("result_pending"))

# ---- C2. parent_id 없고 channel_id 만 있는 경우도 부모 채널로 ----
stateC2 = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
           "channel_id": "PARENT-2",
           "questions": {"req-q2": {
               "task_id": "req-q2", "thread_id": "t2", "channel_id": "t2", "message_id": "q2",
               "num": 2, "title": "질문2", "answered": True, "cleaned": False,
               "result_pending": True, "hold_until": NOW + 1800}}}
posts2, _ = stub_reply(stateC2, [{"task_id": "req-q2", "status": "done", "summary": "완료2"}], NOW)
target2 = posts2[0]["path"].split("/channels/")[1].split("/messages")[0] if posts2 else None
# 질문 스레드(t2)가 있으면 그 스레드로 간다.
check("C2 posts to question thread t2", "t2", target2)

# ---- C3. 질문 스레드가 정리(cleaned)됐어도 다시 열어 답장한다 ----
# 5분 뒤 정리해도 늦게 온 결과가 사라지지 않게 아카이브를 풀고 답장한다(승관님 2026-12-12 지시).
stateC3 = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
           "channel_id": "PARENT-3",
           "questions": {"req-q3": {
               "task_id": "req-q3", "thread_id": "t3", "parent_id": "PARENT-3", "channel_id": "t3",
               "message_id": "q3", "num": 9, "title": "질문3", "answered": True, "cleaned": True,
               "result_pending": True, "hold_until": NOW + 1800}}}
postsC3, stateC3 = stub_reply(stateC3, [{"task_id": "req-q3", "status": "done", "summary": "완료3"}], NOW)
check("C3 reopens archived question thread and replies", 1, len(postsC3))
check("C3 reply goes to the archived thread", "/channels/t3/messages", (postsC3[0].get("path") if postsC3 else None))
check("C3 offset advanced anyway", "0:1", f"0:{stateC3['result_offsets'].get('0')}")

# ---- D. 비-JSON 레코드 뒤 정상 결과가 답장된다 ----
stateD = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "channel_id": "PARENT-D",
          "questions": {"req-d": {
              "task_id": "req-d", "thread_id": "t-d", "parent_id": "PARENT-D",
              "channel_id": "t-d", "message_id": "qd", "num": 3,
              "title": "질문D", "answered": True, "cleaned": False,
              "result_pending": True, "hold_until": NOW + 1800}}}
postsD, stateD = stub_reply(stateD, [None, {"task_id": "req-d", "status": "done", "summary": "완료D"}], NOW)
check("D bad-JSON record did not block the following result", 1, len(postsD))
check("D offsets advanced past both records", "0:2",
      f"0:{stateD['result_offsets'].get('0')}")

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
