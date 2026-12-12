#!/usr/bin/env python3
"""결정 질문 결과 답장 매칭 갭 회귀 테스트 (broker/discord 불필요).

다루는 결함(실측 req-recover-interval):
  `publish-request` 로 만든 결정 질문은 state["questions"](request_id 키 + task_id 필드)에만
  등록되고 state["requests"] 에는 없다. 예전 `_resolve_request` 는 requests 만 뒤져서
  그 결과를 못 찾았고, 결과 답장이 원 스레드에 붙지 않았다(오프셋만 전진).

검증:
  A. _resolve_request: requests 정확일치/접미사 (기존 동작 유지)
  B. _resolve_request: questions — request_id 정확, task_id 정확, 접미사 매칭
  C. _reply_result_sync: 결정 질문 결과 → 그 질문의 thread_id 로 답장 + 아카이브(삭제 아님)
  D. _reply_result_sync: 옛 cleanup_due 값이 남아도 스레드로 전달(아카이브라 살아있음)
  E. _reply_result_sync: 정리(cleaned)된 질문 → 답장 스킵
  F. cleanup_threads: result_pending(hold_until 안)이면 아카이브 안 함 / 지나면 아카이브
  G. 일반 요청 결과는 원 요청 메시지에 딸린 결과 스레드로(지우지 않음)
  PR28-D: 결과→스레드 / 아카이브(삭제 아님) / 부모 포인터 / 결정 분리 스레드
"""
import importlib.util
import os
import sys
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# discord_bridge 는 게이트웨이용으로 `websockets` 를 모듈 최상단에서 import 한다. 이 테스트는
# 브리지의 순수 로직(_resolve_request/_reply_result_sync/cleanup_threads)만 검증하므로
# 게이트웨이 의존성이 없어도 돌아야 한다(필수 체크 tests/run.sh 가 미선언 의존성으로 깨지지 않게).
# websockets 가 없으면 게이트웨이 import 만 스텁으로 채워 넣는다.
try:  # pragma: no cover - 환경에 따라 갈림
    import websockets  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover
    _ws = types.ModuleType("websockets")
    _ws_asyncio = types.ModuleType("websockets.asyncio")
    _ws_client = types.ModuleType("websockets.asyncio.client")

    def _connect(*_a, **_k):  # 실제 연결은 이 테스트에서 쓰지 않는다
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

# ---- C. 결정 질문 결과 → 부모 채널에 답장(버튼 생존) + cleanup_due 세팅 ----
# 결과 메시지(확인 버튼)는 질문 스레드가 아니라 부모 채널로 간다 — 질문 스레드는 5분 뒤
# 삭제되어 버튼이 함께 사라지기 때문. 스레드 cleanup_due 규칙은 그대로 유지된다.
stateC = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "channel_id": "PARENT-CH",
          "questions": {"req-recover-interval": {
              "task_id": "req-recover-interval", "thread_id": "t-thread",
              "parent_id": "PARENT-CH",
              "channel_id": "t-thread", "message_id": "q1", "num": 100047,
              "title": "복구 주기", "answered": True, "cleaned": False,
              "result_pending": True, "hold_until": NOW + 1800}}}
posts, stateC = stub_run(stateC, [{"task_id": "req-recover-interval", "status": "done",
                                   "summary": "주기 C 유지로 확정"}], NOW)
# 승관님 2026-12-11 지시: 결과는 그 질문의 **스레드**에 넣는다(부모 직행 아님).
check("C replied to question thread", "t-thread",
      posts[0]["path"].split("/channels/")[1].split("/messages")[0] if posts else None)
q = stateC["questions"]["req-recover-interval"]
# 결과 직후엔 열어 두고, THREAD_CLEANUP_SECS 뒤 cleanup_threads 가 아카이브(삭제 아님).
check("C cleanup_due set for later archive", NOW + db.THREAD_CLEANUP_SECS, q.get("cleanup_due"))
check("C result_pending cleared", False, q.get("result_pending"))
check("C replied_results recorded", True, "0:0" in stateC["replied_results"])

# ---- D. cleanup_due 이미 지난 질문 → 스킵(답장 안 함), 오프셋 전진 ----
stateD = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "questions": {"req-x": {
              "task_id": "req-x", "thread_id": "t-gone", "channel_id": "t-gone",
              "message_id": "q", "num": 1, "answered": True, "cleaned": False,
              "cleanup_due": NOW - 10}}}
posts, stateD = stub_run(stateD, [{"task_id": "req-x", "status": "done", "summary": "s"}], NOW)
# cleanup_due 가 지났어도 이제는 삭제 대신 아카이브이므로 스레드가 살아있어 결과가 간다.
# (새 방향에서는 cleanup_due 를 세우지 않지만, 옛 상태 호환으로 남은 값은 무시된다.)
check("D reply still delivered to thread (archive, not delete)", 1, len(posts))
check("D offset advanced", 1, stateD["result_offsets"].get("0"))

# ---- E. 정리(cleaned)된 질문 → 다시 열어 답장(늦게 온 결과 유실 방지) ----
stateE = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
          "questions": {"req-y": {
              "task_id": "req-y", "thread_id": "t-cleaned", "channel_id": "t-cleaned",
              "message_id": "q", "num": 2, "answered": True, "cleaned": True}}}
posts, stateE = stub_run(stateE, [{"task_id": "req-y", "status": "done", "summary": "s"}], NOW)
check("E reopens cleaned question thread and replies", 1, len(posts))
check("E reply goes to the cleaned thread", "/channels/t-cleaned/messages", (posts[0].get("path") if posts else None))

# ---- G. 일반 요청 결과는 **요청 메시지에 딸린 결과 스레드**로 간다(지우지 않음) ----
# 승관님 2026-12-11 지시: 결과는 스레드로 확인할 수 있게. 스레드는 삭제 대신 아카이브.
stateG = {"requests": {"req-A": {"channel_id": "chan", "message_id": "msgA", "title": "A"}},
          "result_offsets": {}, "replied_results": [], "result_msgs": {}, "result_threads": {},
          "channel_id": "chan", "questions": {}}
posts, stateG = stub_run(stateG, [{"task_id": "req-A", "status": "done", "summary": "ok"}], NOW)
# 결과 스레드를 만든다(원 요청 메시지에 딸린 스레드 POST).
created = [p for p in posts if "/threads" in p["path"]]
check("G result thread created for request", 1, len(created))
# 결과 본문은 그 스레드로 올라간다.
reply_chans = [p["path"].split("/channels/")[1].split("/messages")[0]
               for p in posts if p["path"].endswith("/messages")]
check("G result posted to created thread", "posted-msg", reply_chans[0] if reply_chans else None)
# result_threads 추적에 이 요청의 스레드가 남는다(삭제 안 함).
check("G result_threads entry kept", True, bool(stateG.get("result_threads") or {}))

# ---- F. cleanup_threads: result_pending(hold_until 안)이면 안 지움 ----
# 새 방향: 스레드는 삭제 대신 아카이브. cleanup_threads 는 archive_thread 를 부른다.
_orig_archive = db.archive_thread
archived = []
db.archive_thread = lambda state, tid: (archived.append(tid), True)[1]
db.save_state = lambda s: None
try:
    stateF = {"questions": {"q": {
        "answered": True, "cleaned": False, "thread_id": "t-hold",
        "result_pending": True, "hold_until": NOW + 100}}}
    real_time = db.time.time
    db.time.time = lambda: NOW
    db.cleanup_threads(stateF)
    check("F hold: not archived before hold_until", [], archived)

    # hold_until 지나면 아카이브(삭제 아님)
    archived.clear()
    db.time.time = lambda: NOW + 200
    stateF["questions"]["q"]["hold_until"] = NOW + 100
    db.cleanup_threads(stateF)
    check("F hold expired: archived (not deleted)", ["t-hold"], archived)
    check("F hold expired: cleaned flag", True, stateF["questions"]["q"].get("cleaned"))
    check("F hold expired: archived flag", True, stateF["questions"]["q"].get("archived"))
    db.time.time = real_time
finally:
    db.archive_thread = _orig_archive
    db.save_state = _orig_save

# ---- H. 같은 task_id 질문 여럿: 정리된 옛 질문 말고 살아있는 질문 스레드로 ----
stH = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
       "channel_id": "PARENT-H",
       "questions": {
           "req-T-dp1": {"task_id": "req-T", "thread_id": "t-old", "channel_id": "t-old",
                         "message_id": "q-old", "num": 1, "title": "old", "answered": True,
                         "cleaned": True, "created_at": 100},
           "req-T-dp2": {"task_id": "req-T", "thread_id": "t-live", "parent_id": "PARENT-H",
                         "channel_id": "t-live", "message_id": "q-live", "num": 2,
                         "title": "live", "answered": True, "cleaned": False, "created_at": 200}}}
check("H resolve picks live question over cleaned", ("req-T-dp2", False, True),
      db._resolve_request(stH, "req-T", NOW))
posts, stH = stub_run(stH, [{"task_id": "req-T", "status": "done", "summary": "s"}], NOW)
check("H replied to live question thread", "t-live",
      posts[0]["path"].split("/channels/")[1].split("/messages")[0] if posts else None)

# ---- I. 접두사 없는 request_id 질문 결과도 답장된다 ----
stI = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
       "channel_id": "PARENT-I",
       "questions": {"plain-q-1": {"task_id": "plain-task", "thread_id": "t-plain",
                                   "parent_id": "PARENT-I",
                                   "channel_id": "t-plain", "message_id": "q", "num": 3,
                                   "title": "plain", "answered": True, "cleaned": False}}}
posts, stI = stub_run(stI, [{"task_id": "plain-q-1", "status": "done", "summary": "s"}], NOW)
check("I non-prefixed question result replied to its thread", "t-plain",
      posts[0]["path"].split("/channels/")[1].split("/messages")[0] if posts else None)

# ---- J. 미답변 질문에 결과가 답장돼도 cleanup_due 를 잡지 않는다 ----
stJ = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
       "channel_id": "PARENT-J",
       "questions": {"req-U": {"task_id": "req-U", "thread_id": "t-unans", "parent_id": "PARENT-J",
                               "channel_id": "t-unans",
                               "message_id": "q", "num": 4, "title": "unanswered",
                               "answered": False, "cleaned": False}}}
posts, stJ = stub_run(stJ, [{"task_id": "req-U", "status": "done", "summary": "s"}], NOW)
check("J replied to question thread", "t-unans",
      posts[0]["path"].split("/channels/")[1].split("/messages")[0] if posts else None)
check("J no cleanup_due set for unanswered", None, stJ["questions"]["req-U"].get("cleanup_due"))

# ---- K. mark_answered 는 hold 필드를 먼저 세우고 answered 를 마지막에 세운다 ----
stK = {"questions": {"req-K": {"task_id": "req-K", "thread_id": "t-k", "channel_id": "t-k",
                               "message_id": "q", "num": 5, "answered": False, "cleaned": False}}}
_orig_produce = db.produce
db.produce = lambda *a, **k: None
db.save_state = lambda s: None
try:
    db.mark_answered("req-K", "approve", "", stK)
finally:
    db.produce = _orig_produce
    db.save_state = _orig_save
kq = stK["questions"]["req-K"]
check("K answered set", True, kq.get("answered"))
check("K result_pending set", True, kq.get("result_pending"))
check("K hold_until set", True, kq.get("hold_until") is not None)
check("K cleanup_due cleared", None, kq.get("cleanup_due"))


# ---- L. 부분 전송 롤백 경로(스크립트 응답) — CodeRabbit #9 ----
def stub_run_scripted(state, results, now, post_script, delete_script):
    """POST/DELETE 응답을 순서대로 스크립팅해 _reply_result_sync 1회 실행.

    post_script: /messages POST 호출마다 꺼낼 (code, body) 리스트.
    delete_script: DELETE 호출마다 꺼낼 (code, body) 리스트.
    """
    posts = []
    deletes = []
    post_q = list(post_script)
    del_q = list(delete_script)

    def fake_consume_new(topic, offsets):
        return [{"partition": 0, "offset": i, "parsed": r} for i, r in enumerate(results)]

    def fake_api(method, path, body=None):
        if method == "POST" and path.startswith("/channels/") and path.endswith("/messages"):
            posts.append({"path": path, "body": body})
            return post_q.pop(0) if post_q else (200, {"id": "extra"})
        if method == "DELETE":
            deletes.append(path)
            return del_q.pop(0) if del_q else (204, {})
        if method == "PATCH":
            return 200, {}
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
    return posts, deletes, state


def _q_state():
    return {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
            "questions": {"req-P": {
                # #26 이후 결과 답장은 질문 스레드가 아니라 **부모 채널**로 간다(스레드는 5분 뒤
                # 삭제돼 버튼이 사라지므로). 부모를 못 찾으면 스킵하므로 fixture 에 parent_id 를 준다.
                "task_id": "req-P", "thread_id": "t-P", "channel_id": "t-P",
                "parent_id": "PARENT-P",
                "message_id": "q", "num": 9, "title": "partial", "answered": True,
                "cleaned": False, "result_pending": True, "hold_until": NOW + 1800}}}


# 여러 메시지로 갈라지는 긴 본문(2개 이상 POST 가 나가게).
_long = "가나다라마바사 " * 3000

# L-1: 첫 POST 성공 → 다음 POST 실패 → 첫 메시지 DELETE 실패 → 평문 폴백 금지, 생존 id 추적.
stL1 = _q_state()
posts, deletes, stL1 = stub_run_scripted(
    stL1, [{"task_id": "req-P", "status": "done", "summary": _long}], NOW,
    post_script=[(200, {"id": "m1"}), (500, {})],
    delete_script=[(500, {})])  # 첫 메시지 삭제 실패
plaintext_posts = [p for p in posts if "content" in (p.get("body") or {}) and "embeds" not in (p.get("body") or {})]
check("L1 no plaintext fallback when survivor retained", 0, len(plaintext_posts))
check("L1 survivor tracked under button", "m1",
      (stL1.get("result_msgs", {}).get("res:0:0", {}) or {}).get("message_id"))

# L-2: 첫 POST 성공 → 다음 POST 실패(일시 5xx) → 첫 메시지 DELETE 성공(전체 롤백).
# #4: 일시 실패로 전부 되돌렸으면 평문 폴백(잘림)을 쓰지 않고 다음 폴에서 embed 전체를
# 재전달한다 — 평문 없음, 추적 없음, 오프셋 미전진(deferred).
stL2 = _q_state()
posts, deletes, stL2 = stub_run_scripted(
    stL2, [{"task_id": "req-P", "status": "done", "summary": _long}], NOW,
    post_script=[(200, {"id": "m1"}), (500, {}), (200, {"id": "fb"})],
    delete_script=[(204, {})])  # 첫 메시지 삭제 성공
plaintext_posts = [p for p in posts if "content" in (p.get("body") or {}) and "embeds" not in (p.get("body") or {})]
check("L2 일시 실패 전체 롤백 → 평문 폴백 없음(#4)", 0, len(plaintext_posts))
check("L2 추적 없음(재전달 대기)", None,
      (stL2.get("result_msgs", {}).get("res:0:0", {}) or {}).get("message_id"))
check("L2 오프셋 미전진(다음 폴 재전달)", {}, stL2.get("result_offsets") or {})

# ================================================================ PR28-D: 새 방향 회귀
# 승관님 2026-12-11 지시: 결과는 스레드로, 스레드는 삭제 대신 아카이브, 부모엔 포인터,
# 결정은 각각 별도 스레드. 아래는 그 4가지를 직접 검증한다.

def run_capture(state, results, now, produced=None):
    """_reply_result_sync 1회. (posts, patches, archives, produced, state) 반환."""
    posts, patches, deletes = [], [], []
    archived = []
    prod = produced if produced is not None else []

    def fake_consume_new(topic, offsets):
        return [{"partition": 0, "offset": i, "parsed": r} for i, r in enumerate(results)]

    def fake_api(method, path, body=None):
        if method == "POST" and path.endswith("/threads"):
            return 200, {"id": "TH-new"}
        if method == "POST" and path.startswith("/channels/") and path.endswith("/messages"):
            posts.append({"path": path, "body": body})
            return 200, {"id": "m-post"}
        if method == "DELETE":
            deletes.append(path)
            return 204, {}
        if method == "PATCH":
            patches.append({"path": path, "body": body})
            if body and body.get("archived") is True:
                archived.append(path.split("/channels/")[1])
            return 200, {}
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    _o_c, _o_a, _o_s, _o_p = db.consume_new, db.api, db.save_state, db.produce
    real_time = db.time.time
    db.consume_new = fake_consume_new
    db.api = fake_api
    db.save_state = lambda st: None
    db.produce = lambda topic, payload: (prod.append((topic, payload)), True)[1]
    db.time.time = lambda: now
    try:
        db._reply_result_sync(state)
    finally:
        db.consume_new, db.api, db.save_state, db.produce = _o_c, _o_a, _o_s, _o_p
        db.time.time = real_time
    return posts, patches, archived, prod, state, deletes


# PR28-D1: 일반 요청 결과가 스레드에 들어가고, 스레드가 삭제되지 않고 아카이브된다.
stD1 = {"requests": {"req-D1": {"channel_id": "PARENT-D1", "message_id": "msgD1",
                                "title": "D1 요청"}},
        "result_offsets": {}, "replied_results": [], "result_msgs": {}, "result_threads": {},
        "channel_id": "PARENT-D1", "questions": {}}
posts, patches, archived, _, stD1, deletes1 = run_capture(
    stD1, [{"task_id": "req-D1", "status": "done", "summary": "결과 본문"}], NOW)
# 결과 본문은 새로 만든 스레드(TH-new)로 간다(부모 PARENT-D1 아님).
body_chans = [p["path"].split("/channels/")[1].split("/messages")[0]
              for p in posts if "embeds" in (p.get("body") or {})]
check("PR28-D1 result posted into thread", "TH-new", body_chans[0] if body_chans else None)
# 결과 직후엔 스레드를 열어 두고(즉시 아카이브 안 함), 삭제도 하지 않는다. 아카이브는
# 유예 뒤 cleanup_threads/sweep 이 맡는다(아래 PR28-D4).
check("PR28-D1 thread not archived immediately", False, "TH-new" in archived)
check("PR28-D1 thread NOT deleted", 0, len([d for d in deletes1 if "TH-new" in d]))

# PR28-D4: 결과 스레드도 유예 뒤 cleanup_threads 가 아카이브(삭제 아님)한다.
_oa = db.archive_thread
_del = []
db.archive_thread = lambda st, tid: (_del.append(tid), True)[1]
db.save_state = lambda st: None
try:
    stD4 = {"questions": {"q": {"answered": True, "cleaned": False, "thread_id": "TH-x",
                                "cleanup_due": NOW - 1, "result_pending": False}}}
    real_time = db.time.time
    db.time.time = lambda: NOW
    db.cleanup_threads(stD4)
    check("PR28-D4 result/question thread archived after due", ["TH-x"], _del)
    check("PR28-D4 archived flag set", True, stD4["questions"]["q"].get("archived"))
    db.time.time = real_time
finally:
    db.archive_thread = _oa
    db.save_state = _orig_save

# PR28-D2: 부모 채널에 '결과 → 스레드' 포인터가 남는다.
ptr = [p for p in posts if p["path"].startswith("/channels/PARENT-D1/")
       and "content" in (p.get("body") or {}) and "<#TH-new>" in (p["body"]["content"] or "")]
check("PR28-D2 pointer in parent channel", 1, len(ptr))

# PR28-D3: 결과 payload 에 결정이 있으면 각각 decision_requests 토픽으로 올라간다(별도 스레드).
stD3 = {"requests": {"req-D3": {"channel_id": "PARENT-D3", "message_id": "msgD3",
                                "title": "D3 요청"}},
        "result_offsets": {}, "replied_results": [], "result_msgs": {}, "result_threads": {},
        "channel_id": "PARENT-D3", "questions": {}}
produced = []
posts3, _, _, produced, stD3, _ = run_capture(
    stD3, [{"task_id": "req-D3", "status": "done", "summary": "결정 필요",
            "decisions": [{"title": "결정 A", "options": [{"label": "예"}]},
                          {"title": "결정 B", "options": [{"label": "아니오"}]}]}], NOW,
    produced=produced)
dec_topic = [t for (t, _p) in produced if t == db.REQ_TOPIC]
check("PR28-D3 two decisions emitted to decision_requests", 2, len(dec_topic))
rids = [p.get("request_id") for (t, p) in produced if t == db.REQ_TOPIC]
check("PR28-D3 decision request_ids distinct", True, len(set(rids)) == len(rids) == 2)
# 결정은 부모 채널 요약에 섞이지 않는다(포인터/본문에 결정 제목이 안 들어간다).
leaked = [p for p in posts3 if "결정 A" in ((p.get("body") or {}).get("content") or "")]
check("PR28-D3 decisions not mixed into parent post", 0, len(leaked))

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
