#!/usr/bin/env python3
"""PR 후속: 스레드 폴백 + UX K/G 회귀 테스트 (broker/discord 불필요).

다루는 변경(2026-12-11 승인):
  ① 요청 메시지 삭제 시 스레드 폴백 — 원 메시지 스레드 생성이 10008(Unknown Message)로
     실패하면 부모 채널 **본문 폴백 대신** 채널에 새 공개 스레드를 만든다. 같은 task 에
     스레드가 두 번 만들어지지 않는다(캐시·실패 기억).
  ② UX K — 결과 확인 버튼(`res:`)이 즉시 DELETE 하지 않고, "반영했습니다" 확인 글을 먼저
     게시한 뒤 archive(삭제 아님)한다.
  ③ UX G — 자유서술 답을 options label 과 대조해 정규화한다(일치=label, 불일치=raw + matched:false).
"""
import importlib.util
import os
import sys
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

try:  # pragma: no cover - 환경에 따라 갈림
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


_orig_api = db.api
_orig_save = db.save_state


def with_api(fake):
    """db.api / db.save_state 를 스텁으로 바꾸는 컨텍스트 매니저."""
    class _Ctx:
        def __enter__(self):
            db.api = fake
            db.save_state = lambda s: None
            return self

        def __exit__(self, *exc):
            db.api = _orig_api
            db.save_state = _orig_save
    return _Ctx()


# ============================================================ ① 스레드 폴백
def test_thread_fallback_message_gone():
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        # 원 요청 메시지에 딸린 스레드 생성은 '메시지 없음(10008)'로 실패.
        if method == "POST" and "/messages/" in path and path.endswith("/threads"):
            return 404, {"code": 10008, "message": "Unknown Message"}
        # 채널 공개 스레드 생성은 성공.
        if method == "POST" and path.endswith("/threads"):
            return 201, {"id": "CH-TH"}
        # 캐시 검증용 GET.
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    state = {"result_threads": {}, "channel_id": "PARENT", "result_sweep_watermark": {}}
    req = {"channel_id": "PARENT", "message_id": "deleted-msg", "title": "삭제된 요청"}
    with with_api(fake_api):
        th = db._result_thread_for(state, "req-X", req)
        check("① fallback returns channel thread", "CH-TH", th)
        check("① thread cached in result_threads", "CH-TH", state["result_threads"].get("req-X"))
        check("① message-gone remembered", True, "req-X" in (state.get("result_thread_msg_gone") or []))
        # 두 번째 호출은 캐시로 재사용 — 새 스레드를 또 만들지 않는다.
        th2 = db._result_thread_for(state, "req-X", req)
        check("① second call reuses cache", "CH-TH", th2)
    chan_thread_posts = [c for c in calls if c[0] == "POST" and c[1] == "/channels/PARENT/threads"]
    check("① exactly one channel thread created", 1, len(chan_thread_posts))
    # 채널 스레드 본문은 부모 채널 메시지가 아니라 스레드에 올라가야 하지만,
    # 여기서는 스레드 '생성'만 검증한다(_reply_result_sync 가 그 스레드로 게시).


def test_thread_fallback_no_duplicate_on_retry_within_gone():
    """메시지-소멸이 기억된 뒤 다음 폴에서 같은 실패 POST 를 다시 시도하지 않는다."""
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST" and "/messages/" in path and path.endswith("/threads"):
            return 404, {"code": 10008}
        if method == "POST" and path.endswith("/threads"):
            return 201, {"id": "CH-TH2"}
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    state = {"result_threads": {}, "channel_id": "PARENT",
             "result_thread_msg_gone": ["req-Y"], "result_sweep_watermark": {}}
    req = {"channel_id": "PARENT", "message_id": "deleted-msg", "title": "요청"}
    with with_api(fake_api):
        th = db._result_thread_for(state, "req-Y", req)
    check("① gone-remembered goes straight to channel thread", "CH-TH2", th)
    msg_thread_attempts = [c for c in calls if c[0] == "POST" and "/messages/" in c[1]]
    check("① no re-attempt of message thread", 0, len(msg_thread_attempts))


# ============================================================ ② UX K — 확인 글 → 아카이브
def test_ack_posts_confirm_then_archives():
    seq = []

    def fake_api(method, path, body=None):
        if method == "POST" and path == "/channels/TH-1/messages":
            seq.append(("POST", path, (body or {}).get("content", "")))
            return 200, {"id": "confirm-msg"}
        if method == "PATCH" and path == "/channels/TH-1":
            seq.append(("PATCH", path, body))
            return 200, {}
        if method == "DELETE":
            seq.append(("DELETE", path, None))
            return 204, {}
        return 200, {}

    state = {"result_msgs": {"res:0:0": {"channel_id": "TH-1", "message_id": "m1",
                                         "message_ids": ["m1"], "thread_id": "TH-1"}}}
    with with_api(fake_api):
        db.ack_result_message(state, "res:0:0", {})
    # 확인 글이 먼저, 아카이브가 다음.
    kinds = [s[0] for s in seq]
    check("② confirm post before archive", ["POST", "PATCH"], kinds)
    check("② confirm text mentions 반영", True, "반영" in (seq[0][2] or ""))
    check("② archived true (not deleted)", True, (seq[1][2] or {}).get("archived"))
    check("② no DELETE call", 0, len([s for s in seq if s[0] == "DELETE"]))
    check("② tracking popped", None, state["result_msgs"].get("res:0:0"))


def test_ack_non_thread_still_deletes_messages():
    """스레드가 아닌 옛 결과 메시지는 기존대로 메시지만 지운다(회귀 보존)."""
    deleted = []

    def fake_api(method, path, body=None):
        if method == "DELETE":
            deleted.append(path)
            return 204, {}
        return 200, {}

    state = {"result_msgs": {"res:1:1": {"channel_id": "PARENT", "message_id": "m1",
                                         "message_ids": ["m1", "m2"]}}}
    with with_api(fake_api):
        db.ack_result_message(state, "res:1:1", {})
    check("② non-thread deletes both messages", 2, len(deleted))
    check("② non-thread tracking popped", None, state["result_msgs"].get("res:1:1"))


# ============================================================ ③ UX G — 자유텍스트 정규화
def test_normalize_matches_label():
    meta = {"options": [{"label": "수치·지표"}, {"label": "공개 산출물"}]}
    check("③ exact label matches", ("수치·지표", True, 0), db.normalize_decision(meta, "수치·지표"))
    check("③ whitespace/case-insensitive", ("공개 산출물", True, 1),
          db.normalize_decision(meta, "  공개  산출물 "))
    check("③ free text no match keeps raw", ("그냥 다 좋아요", False, None),
          db.normalize_decision(meta, "그냥 다 좋아요"))


def test_mark_answered_normalizes_and_flags():
    st = {"questions": {"req-N": {"task_id": "req-N", "thread_id": "t", "channel_id": "t",
                                  "message_id": "q", "num": 7, "answered": False, "cleaned": False,
                                  "options": [{"label": "K·G 먼저"}, {"label": "전부"}]}}}
    _o_produce = db.produce
    db.produce = lambda *a, **k: None
    try:
        with with_api(lambda m, p, b=None: (200, {})):
            d, matched, idx = db.mark_answered("req-N", "K·G 먼저", "K·G 먼저", st)
            check("③ matched answer returns label", ("K·G 먼저", True, 0), (d, matched, idx))
            q = st["questions"]["req-N"]
            check("③ meta decision = label", "K·G 먼저", q.get("decision"))
            check("③ meta decision_matched True", True, q.get("decision_matched"))
            check("③ meta option index", 0, q.get("decision_option_index"))
    finally:
        db.produce = _o_produce


def test_mark_answered_unmatched_keeps_raw():
    st = {"questions": {"req-M": {"task_id": "req-M", "thread_id": "t", "channel_id": "t",
                                  "message_id": "q", "num": 8, "answered": False, "cleaned": False,
                                  "options": [{"label": "예"}, {"label": "아니오"}]}}}
    _o_produce = db.produce
    db.produce = lambda *a, **k: None
    try:
        with with_api(lambda m, p, b=None: (200, {})):
            d, matched, idx = db.mark_answered("req-M", "음 그냥 나중에 할게요", "음 그냥 나중에 할게요", st)
            check("③ unmatched keeps raw", ("음 그냥 나중에 할게요", False, None), (d, matched, idx))
            q = st["questions"]["req-M"]
            check("③ meta decision = raw", "음 그냥 나중에 할게요", q.get("decision"))
            check("③ meta decision_matched False", False, q.get("decision_matched"))
    finally:
        db.produce = _o_produce


test_thread_fallback_message_gone()
test_thread_fallback_no_duplicate_on_retry_within_gone()
test_ack_posts_confirm_then_archives()
test_ack_non_thread_still_deletes_messages()
test_normalize_matches_label()
test_mark_answered_normalizes_and_flags()
test_mark_answered_unmatched_keeps_raw()

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
