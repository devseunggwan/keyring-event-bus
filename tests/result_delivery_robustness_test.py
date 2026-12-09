#!/usr/bin/env python3
"""결과 답장 전달·복구 견고화 회귀 테스트 (broker/discord 불필요).

PR #24 CodeRabbit 2차 리뷰 대응을 고정한다:
  #1  _split_text_on_boundary: 펜스 조정 뒤 cut 이 0 이 되지 않아 무한 루프·빈 청크가 없다.
  #4  _recent_thread_messages: 오래된→최신으로 **한 번만** 정렬해 돌려준다(호출부 재반전 없음).
  #3/#6 _recent_thread_messages: 끝까지 못 덮으면(HTTP 오류·상한) complete=False 로 워터마크 보존.
  #5  _reply_result_sync: 한 레코드가 일시 실패로 보류되면 그 파티션의 뒤 레코드를 처리하지 않는다.
  #7  _reply_result_sync: 일부 조각만 전달 + 앞 조각 삭제 불가 → pending 으로 미루고 답장 완료/오프셋 전진 안 함.
      _retry_pending_results: 다음 폴에서 미전송 조각만 이어 붙여 완료한다(전문 재전송 없음).
  #8(minor) _reply_result_sync: 버튼 PATCH 실패 → result_msgs.button_pending, _retry_pending_buttons 로 재부착.

실행: python3 tests/result_delivery_robustness_test.py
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
        print(f"PASS | {name}")
        pass_n += 1
    else:
        print(f"FAIL | {name} | expected={expected!r} actual={actual!r}")
        fail_n += 1


NOW = 1_800_000_000
_orig_consume_new = db.consume_new
_orig_api = db.api
_orig_save = db.save_state
_orig_time = db.time.time


def restore():
    db.consume_new = _orig_consume_new
    db.api = _orig_api
    db.save_state = _orig_save
    db.time.time = _orig_time


# ---------------------------------------------------------------- #1 무한루프/빈청크 방지
for label, txt in [
    ("백틱만", "`" * 50),
    ("맨앞 백틱 런 + 긴 본문", "```" + ("z" * 500)),
    ("펜스 중간", "```\n" + ("a" * 300) + "\n```\n" + ("b" * 300)),
]:
    chunks = db._split_text_on_boundary(txt, 32)
    check(f"#1 {label} 청크 비어있지 않음", True, all(len(c) > 0 for c in chunks) and len(chunks) > 0)

# ---------------------------------------------------------------- #4/#3/#6 _recent_thread_messages


def _stub_recent(pages):
    """pages: list of (code, msgs) — 호출 순서대로 소비."""
    seq = list(pages)

    def fake_api(method, path, body=None):
        if method == "GET" and "/messages" in path:
            return seq.pop(0) if seq else (200, [])
        return 200, {}

    db.api = fake_api


class _B:
    def __init__(self, state):
        self.state = state
    _recent_thread_messages = db.Bridge._recent_thread_messages


# #2: 워터마크 없는 첫 스캔은 히스토리를 ingest 하지 않고 최신 1개로 기준선만 세운다.
_stub_recent([(200, [{"id": "newest"}])])
b0 = _B({"result_sweep_watermark": {}})
msgs0, complete0 = b0._recent_thread_messages("T0")
check("#2 첫 스캔 → 기준선 1개만", 1, len(msgs0))
check("#2 첫 스캔 → _baseline 표시", True, bool(msgs0 and msgs0[0].get("_baseline")))
check("#2 첫 스캔 → complete", True, complete0)

# #4: API 는 최신→오래된 순으로 준다. 반환은 오래된→최신(한 번만 반전).
_stub_recent([(200, [{"id": "5"}, {"id": "4"}, {"id": "3"}])])
b4 = _B({"result_sweep_watermark": {"T": "2"}})
msgs, complete = b4._recent_thread_messages("T")
check("#4 오래된→최신 정렬", ["3", "4", "5"], [m["id"] for m in msgs])
check("#4 짧은 페이지(끝) → complete", True, complete)

# #3/#6: 워터마크까지 도달 → complete, 그 이전만 수집.
b = _B({"result_sweep_watermark": {"T2": "3"}})
_stub_recent([(200, [{"id": "5"}, {"id": "4"}, {"id": "3"}, {"id": "2"}])])
msgs, complete = b._recent_thread_messages("T2")
check("#3 워터마크 도달 시 그 위만 수집", ["4", "5"], [m["id"] for m in msgs])
check("#3 워터마크 도달 → complete", True, complete)

# #6: HTTP 오류로 중간 정지 → complete=False(워터마크 전진 금지 신호).
b2 = _B({"result_sweep_watermark": {"T3": "10"}})
_stub_recent([(500, {})])
msgs, complete = b2._recent_thread_messages("T3")
check("#6 HTTP 오류 → 수집 없음", 0, len(msgs))
check("#6 HTTP 오류 → complete=False", False, complete)

restore()


# ---------------------------------------------------------------- 공용 stub 러너
def run_reply(state, results, post_script, delete_script=None, patch_script=None):
    """_reply_result_sync 1회 실행. (posts, deletes, patches, state) 반환."""
    posts, deletes, patches = [], [], []
    post_q = list(post_script)
    del_q = list(delete_script or [])
    pat_q = list(patch_script or [])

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
            patches.append(path)
            return pat_q.pop(0) if pat_q else (200, {})
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    db.consume_new = fake_consume_new
    db.api = fake_api
    db.save_state = lambda s: None
    db.time.time = lambda: NOW
    try:
        db._reply_result_sync(state)
    finally:
        restore()
    return posts, deletes, patches, state


def _req_state():
    return {"requests": {"req-P": {"channel_id": "CH", "message_id": "orig",
                                   "title": "t", "created_at": 1}},
            "result_offsets": {}, "replied_results": [], "result_msgs": {},
            "questions": {}, "result_threads": {}}


# ---------------------------------------------------------------- #5 파티션 정지
st5 = _req_state()
posts5, _, _, st5 = run_reply(
    st5,
    [{"task_id": "req-P", "status": "done", "summary": "짧은 결과1"},
     {"task_id": "req-P", "status": "done", "summary": "짧은 결과2"}],
    post_script=[(500, {}), (500, {})],  # 첫 레코드: embed POST 실패 + 평문 폴백도 실패(일시)
)
check("#5 뒤 레코드(결과2) 미처리", False,
      any("결과2" in (p.get("body", {}).get("content") or "") for p in posts5))
check("#5 첫 레코드만 시도(embed+폴백 2회)", 2, len(posts5))
check("#5 오프셋 전진 안 함", {}, st5.get("result_offsets") or {})
check("#5 replied 비어있음", [], st5.get("replied_results") or [])

# ---------------------------------------------------------------- #7 부분 전달 → pending
_long = "가나다라마바사 " * 3000  # 여러 조각으로 분할되는 본문
st7 = _req_state()
posts7, deletes7, _, st7 = run_reply(
    st7,
    [{"task_id": "req-P", "status": "done", "summary": _long}],
    post_script=[(200, {"id": "m1"}), (500, {})],  # 첫 조각 성공, 다음 조각 실패
    delete_script=[(500, {})],                     # 앞 조각 삭제 실패(스레드에 남음)
)
plaintext7 = [p for p in posts7 if "content" in (p.get("body") or {})]
check("#7 앞 조각 남음 → 전문 평문 재전송 없음", 0, len(plaintext7))
pend = st7.get("pending_result_deliveries") or {}
check("#7 pending 등록됨", 1, len(pend))
check("#7 답장 완료 표시 안 함", [], st7.get("replied_results") or [])
check("#7 오프셋 전진 안 함", {}, st7.get("result_offsets") or {})

# #7 재시도: 미전송 조각만 이어 붙여 완료.
pend_rec = list(pend.values())[0]
unsent_n = len(pend_rec.get("unsent") or [])
check("#7 미전송 조각 1개 이상 저장", True, unsent_n >= 1)
ok_posts = [(200, {"id": f"c{i}"}) for i in range(unsent_n)]
db.api = (lambda seq: (lambda m, p, b=None: (
    seq.pop(0) if (m == "POST" and p.endswith("/messages") and seq) else (200, {}))))(list(ok_posts))
db.save_state = lambda s: None
db.time.time = lambda: NOW
try:
    db._retry_pending_results(st7)
finally:
    restore()
check("#7 재시도 후 pending 비움", 0, len(st7.get("pending_result_deliveries") or {}))
check("#7 재시도 후 답장 완료 표시", True, "0:0" in (st7.get("replied_results") or []))
check("#7 재시도 후 오프셋 전진", 1, (st7.get("result_offsets") or {}).get("0"))

# ---------------------------------------------------------------- #8 버튼 PATCH 실패 → 재부착
st8 = _req_state()
_, _, patches8, st8 = run_reply(
    st8,
    [{"task_id": "req-P", "status": "done", "summary": "짧은 결과"}],
    post_script=[(200, {"id": "m1"})],
    patch_script=[(500, {})],  # 버튼 부착 실패
)
rm8 = (st8.get("result_msgs") or {}).get("res:0:0") or {}
check("#8 버튼 부착 실패 → button_pending", True, rm8.get("button_pending"))

db.api = lambda m, p, b=None: ((200, {}) if m == "PATCH" else (200, {}))
db.save_state = lambda s: None
try:
    db._retry_pending_buttons(st8)
finally:
    restore()
rm8b = (st8.get("result_msgs") or {}).get("res:0:0") or {}
check("#8 재부착 성공 → button_pending 해제", False, bool(rm8b.get("button_pending")))

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
