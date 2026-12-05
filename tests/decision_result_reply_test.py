#!/usr/bin/env python3
"""결정 질문 결과 답장 매칭 갭 회귀 테스트 (broker/discord 불필요).

다루는 결함(실측 req-recover-interval):
  `publish-request` 로 만든 결정 질문은 state["questions"](request_id 키 + task_id 필드)에만
  등록되고 state["requests"] 에는 없다. 예전 `_resolve_request` 는 requests 만 뒤져서
  그 결과를 못 찾았고, 결과 답장이 원 스레드에 붙지 않았다(오프셋만 전진).

검증:
  A. _resolve_request: requests 정확일치/접미사 (기존 동작 유지)
  B. _resolve_request: questions — request_id 정확, task_id 정확, 접미사 매칭
  C. _reply_result_sync: 결정 질문 결과 → 그 질문의 thread_id 로 답장 + cleanup_due 세팅
  D. _reply_result_sync: cleanup_due 이미 지난 질문 → 답장 스킵(로그만), 오프셋 전진
  E. _reply_result_sync: 정리(cleaned)된 질문 → 답장 스킵
  F. cleanup_threads: result_pending(hold_until 안)이면 지우지 않음 / hold_until 지나면 정리
  G. 일반 요청 결과는 여전히 requests 경로(회귀)
"""
import importlib.util
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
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


# ---- A. requests 경로(기존 동작 유지) ----
st = {"requests": {"req-A": {"channel_id": "c", "message_id": "m", "title": "A"},
                   "req-A-fix": {"channel_id": "c", "message_id": "m2", "title": "Afix"}},
      "questions": {}}
check("A exact request", ("req-A", False, False), db._resolve_request(st, "req-A"))
check("A suffix picks longest parent", ("req-A-fix", True, False),
      db._resolve_request(st, "req-A-fix-retry1"))
check("A suffix to req-A", ("req-A", True, False), db._resolve_request(st, "req-A-zzz"))
check("A no match", (None, False, False), db._resolve_request(st, "req-UNKNOWN"))

# ---- B. questions 경로(결정 질문) ----
stq = {"requests": {}, "questions": {
    "req-recover-interval": {"task_id": "req-recover-interval", "thread_id": "t1",
                             "channel_id": "t1", "message_id": "q1", "num": 100047,
                             "title": "복구 주기", "answered": True, "cleaned": False},
    "ask-123": {"task_id": "req-parent", "thread_id": "t2", "channel_id": "t2",
                "message_id": "q2", "num": 100048, "title": "부모", "answered": True, "cleaned": False},
}}
check("B question exact request_id", ("req-recover-interval", False, True),
      db._resolve_request(stq, "req-recover-interval"))
check("B question by task_id field", ("ask-123", False, True),
      db._resolve_request(stq, "req-parent"))
check("B question suffix", ("req-recover-interval", True, True),
      db._resolve_request(stq, "req-recover-interval-followup"))

# ---- helpers: consume_new/api 스텁 ----
_orig_consume_new = db.consume_new
_orig_api = db.api
_orig_save = db.save_state


def stub_run(state, results, now):
    """_reply_result_sync 1회를 스텁 환경에서 돌리고 (posts, state) 반환."""
    posts = []

    def fake_consume_new(topic, offsets):
        recs = []
        for i, r in enumerate(results):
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
    real_time = db.time.time
    db.time.time = lambda: now
    try:
        db._reply_result_sync(state)
    finally:
        db.consume_new = _orig_consume_new
        db.api = _orig_api
        db.save_state = _orig_save
        db.time.time = real_time
    return posts, state


NOW = 1_800_000_000

# ---- C. 결정 질문 결과 → 그 스레드에 답장 + cleanup_due 세팅 ----
stateC = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "questions": {"req-recover-interval": {
              "task_id": "req-recover-interval", "thread_id": "t-thread",
              "channel_id": "t-thread", "message_id": "q1", "num": 100047,
              "title": "복구 주기", "answered": True, "cleaned": False,
              "result_pending": True, "hold_until": NOW + 1800}}}
posts, stateC = stub_run(stateC, [{"task_id": "req-recover-interval", "status": "done",
                                   "summary": "주기 C 유지로 확정"}], NOW)
check("C replied to question thread", "t-thread",
      posts[0]["path"].split("/channels/")[1].split("/messages")[0] if posts else None)
q = stateC["questions"]["req-recover-interval"]
check("C cleanup_due set after reply", NOW + db.THREAD_CLEANUP_SECS, q.get("cleanup_due"))
check("C result_pending cleared", False, q.get("result_pending"))
check("C replied_results recorded", True, "0:0" in stateC["replied_results"])

# ---- D. cleanup_due 이미 지난 질문 → 스킵(답장 안 함), 오프셋 전진 ----
stateD = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "questions": {"req-x": {
              "task_id": "req-x", "thread_id": "t-gone", "channel_id": "t-gone",
              "message_id": "q", "num": 1, "answered": True, "cleaned": False,
              "cleanup_due": NOW - 10}}}
posts, stateD = stub_run(stateD, [{"task_id": "req-x", "status": "done", "summary": "s"}], NOW)
check("D no reply when cleanup_due passed", 0, len(posts))
check("D offset advanced anyway", 1, stateD["result_offsets"].get("0"))

# ---- E. 정리(cleaned)된 질문 → 스킵 ----
stateE = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "questions": {"req-y": {
              "task_id": "req-y", "thread_id": "t-cleaned", "channel_id": "t-cleaned",
              "message_id": "q", "num": 2, "answered": True, "cleaned": True}}}
posts, stateE = stub_run(stateE, [{"task_id": "req-y", "status": "done", "summary": "s"}], NOW)
check("E no reply when question cleaned", 0, len(posts))

# ---- G. 일반 요청 결과는 requests 경로(회귀): 원 메시지 스레드 생성 ----
stateG = {"requests": {"req-A": {"channel_id": "chan", "message_id": "msgA", "title": "A"}},
          "result_offsets": {}, "replied_results": [], "result_msgs": {}, "result_threads": {},
          "questions": {}}
posts, stateG = stub_run(stateG, [{"task_id": "req-A", "status": "done", "summary": "ok"}], NOW)
# 결과 스레드 생성 요청 + 답장 POST 두 번 → 마지막 답장 대상은 생성된 스레드
created = [p for p in posts if "/threads" in p["path"]]
check("G result thread created for request", 1, len(created))

# ---- F. cleanup_threads: result_pending(hold_until 안)이면 안 지움 ----
_orig_del = db.delete_thread_and_anchor
deleted = []
db.delete_thread_and_anchor = lambda state, tid, parent=None: (deleted.append(tid), 0)[1]
db.save_state = lambda s: None
try:
    stateF = {"questions": {"q": {
        "answered": True, "cleaned": False, "thread_id": "t-hold",
        "result_pending": True, "hold_until": NOW + 100}}}
    real_time = db.time.time
    db.time.time = lambda: NOW
    db.cleanup_threads(stateF)
    check("F hold: not deleted before hold_until", [], deleted)

    # hold_until 지나면 정리
    deleted.clear()
    db.time.time = lambda: NOW + 200
    stateF["questions"]["q"]["hold_until"] = NOW + 100
    db.cleanup_threads(stateF)
    check("F hold expired: deleted", ["t-hold"], deleted)
    check("F hold expired: cleaned flag", True, stateF["questions"]["q"].get("cleaned"))
    db.time.time = real_time
finally:
    db.delete_thread_and_anchor = _orig_del
    db.save_state = _orig_save

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
