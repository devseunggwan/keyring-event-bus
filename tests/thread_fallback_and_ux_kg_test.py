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


# ============================================================ ④ Major — 버튼 index 보존 / 정확 일치 우선
def test_button_index_preserved_over_whitespace_collision():
    """options=["A B","AB"] 에서 두 번째 버튼(index 1)은 "AB"·index 1 로 기록된다(회귀 방지)."""
    meta = {"options": [{"label": "A B"}, {"label": "AB"}]}
    check("④ button idx1 → 'AB'", ("AB", True, 1), db.normalize_decision(meta, "AB", index=1))
    check("④ button idx0 → 'A B'", ("A B", True, 0), db.normalize_decision(meta, "A B", index=0))


def test_mark_answered_button_index_preserved():
    st = {"questions": {"req-B": {"task_id": "req-B", "thread_id": "t", "channel_id": "t",
                                  "message_id": "q", "num": 9, "answered": False, "cleaned": False,
                                  "options": [{"label": "A B"}, {"label": "AB"}]}}}
    _o_produce = db.produce
    db.produce = lambda *a, **k: None
    try:
        with with_api(lambda m, p, b=None: (200, {})):
            d, matched, idx = db.mark_answered("req-B", "AB", "AB", st, index=1)
            check("④ button answer keeps 'AB' index 1", ("AB", True, 1), (d, matched, idx))
            q = st["questions"]["req-B"]
            check("④ meta decision 'AB'", "AB", q.get("decision"))
            check("④ meta option index 1", 1, q.get("decision_option_index"))
    finally:
        db.produce = _o_produce


def test_free_text_exact_label_before_whitespace():
    """자유텍스트 'AB' 는 공백 제거로 'A B'(0)에 먼저 매칭되지 않고 정확 일치 'AB'(1)로 간다."""
    meta = {"options": [{"label": "A B"}, {"label": "AB"}]}
    check("④ free 'AB' exact-first → index 1", ("AB", True, 1), db.normalize_decision(meta, "AB"))
    # 공백 변형은 정확 일치가 없으니 무시 매칭으로 index 0.
    check("④ free 'A   B' whitespace → index 0", ("A B", True, 0), db.normalize_decision(meta, "A   B"))


def test_free_text_multi_space_exact_match():
    meta = {"options": [{"label": "공백  두개"}, {"label": "공백 두개"}]}
    check("④ exact multi-space label matched exactly", ("공백  두개", True, 0),
          db.normalize_decision(meta, "공백  두개"))


# ============================================================ ⑤ Minor — 확인 POST 실패 시 아카이브 보류
def test_ack_confirm_post_failure_defers_archive():
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path))
        if method == "POST" and path == "/channels/TH-2/messages":
            return 500, {}  # 확인 글 게시 실패
        if method == "PATCH" and path == "/channels/TH-2":
            return 200, {}
        return 200, {}

    state = {"result_msgs": {"res:2:2": {"channel_id": "TH-2", "message_id": "m",
                                         "message_ids": ["m"], "thread_id": "TH-2"}}}
    with with_api(fake_api):
        db.ack_result_message(state, "res:2:2", {})
    check("⑤ no archive on confirm failure", 0, len([c for c in calls if c[0] == "PATCH"]))
    check("⑤ tracking retained on confirm failure", True, state["result_msgs"].get("res:2:2") is not None)


def test_ack_confirm_ok_archive_fail_keeps_ack_confirmed():
    """확인 글은 성공, 아카이브 실패 → ack_confirmed 남기고 재시도 때 중복 확인 글 없이 아카이브만."""
    posts = []
    patches = []

    def fake_api(method, path, body=None):
        if method == "POST" and path == "/channels/TH-3/messages":
            posts.append(path)
            return 200, {"id": "c"}
        if method == "PATCH" and path == "/channels/TH-3":
            patches.append(path)
            return 500, {}  # 아카이브 실패
        return 200, {}

    state = {"result_msgs": {"res:3:3": {"channel_id": "TH-3", "message_id": "m",
                                         "message_ids": ["m"], "thread_id": "TH-3"}}}
    with with_api(fake_api):
        db.ack_result_message(state, "res:3:3", {})
    rm = state["result_msgs"].get("res:3:3") or {}
    check("⑤ confirm posted once", 1, len(posts))
    check("⑤ archive attempted", 1, len(patches))
    check("⑤ ack_confirmed set (archive retry pending)", True, rm.get("ack_confirmed"))
    # 두 번째 클릭: 확인 글은 다시 안 올리고 아카이브만 재시도.
    def fake_api2(method, path, body=None):
        if method == "POST" and path == "/channels/TH-3/messages":
            posts.append(path)
            return 200, {"id": "c2"}
        if method == "PATCH" and path == "/channels/TH-3":
            patches.append(path)
            return 200, {}  # 이번엔 성공
        return 200, {}

    with with_api(fake_api2):
        db.ack_result_message(state, "res:3:3", {})
    check("⑤ no duplicate confirm on retry", 1, len(posts))
    check("⑤ archive retried and succeeded, tracking popped", None, state["result_msgs"].get("res:3:3"))


# ============================================================ ⑥ Minor — 캐시 GET 일시 실패 시 중복 생성 금지
def test_cached_thread_transient_failure_no_duplicate():
    created = []

    def fake_api(method, path, body=None):
        if method == "GET" and path == "/channels/CACHED-TH":
            return 500, {}  # 일시 오류
        if method == "POST" and path.endswith("/threads"):
            created.append(path)
            return 201, {"id": "NEW-TH"}
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    state = {"result_threads": {"req-C": "CACHED-TH"}, "channel_id": "P",
             "result_sweep_watermark": {}}
    req = {"channel_id": "P", "message_id": "gone", "title": "t"}
    with with_api(fake_api):
        th = db._result_thread_for(state, "req-C", req)
    check("⑥ transient GET keeps cached thread", "CACHED-TH", th)
    check("⑥ no duplicate thread created", 0, len(created))


def test_cached_thread_404_creates_new():
    created = []

    def fake_api(method, path, body=None):
        if method == "GET" and path == "/channels/DEAD-TH":
            return 404, {}
        if method == "POST" and path.endswith("/threads"):
            created.append(path)
            return 201, {"id": "NEW-TH"}
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    state = {"result_threads": {"req-D": "DEAD-TH"}, "channel_id": "P",
             "result_sweep_watermark": {}}
    req = {"channel_id": "P", "message_id": "gone", "title": "t"}
    with with_api(fake_api):
        th = db._result_thread_for(state, "req-D", req)
    check("⑥ 404 confirms missing → new thread", "NEW-TH", th)


def test_fallback_seeds_watermark():
    def fake_api(method, path, body=None):
        if method == "POST" and "/messages/" in path and path.endswith("/threads"):
            return 404, {"code": 10008}
        if method == "POST" and path.endswith("/threads"):
            return 201, {"id": "FB-TH"}
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    state = {"result_threads": {}, "channel_id": "P", "result_sweep_watermark": {}}
    req = {"channel_id": "P", "message_id": "gone", "title": "t"}
    with with_api(fake_api):
        db._result_thread_for(state, "req-F", req)
    check("⑥ fallback seeds watermark to thread id", "FB-TH",
          state["result_sweep_watermark"].get("FB-TH"))


# ============================================================ ⑦ 브리지가 모르는 task(앱 채팅) 폴백
def _run_reply(state, results, now, thread_ids=None):
    """_reply_result_sync 1회. (thread_creates, posts, state) 반환."""
    threads, posts = [], []
    ids = list(thread_ids or [])
    counter = {"n": 0}

    def fake_consume_new(topic, offsets):
        return [{"partition": 0, "offset": i, "parsed": r} for i, r in enumerate(results)]

    def fake_api(method, path, body=None):
        if method == "POST" and path.endswith("/threads"):
            counter["n"] += 1
            tid = ids.pop(0) if ids else f"TH-{counter['n']}"
            threads.append({"path": path, "tid": tid})
            return 201, {"id": tid}
        if method == "POST" and path.startswith("/channels/") and path.endswith("/messages"):
            posts.append({"path": path, "body": body})
            return 200, {"id": "m-post"}
        if method == "PATCH":
            return 200, {}
        if method == "GET":
            return 200, {"id": path.rsplit("/", 1)[-1]}
        return 200, {}

    _o = (db.consume_new, db.api, db.save_state, db.produce)
    real_time = db.time.time
    db.consume_new = fake_consume_new
    db.api = fake_api
    db.save_state = lambda st: None
    db.produce = lambda topic, payload: True
    db.time.time = lambda: now
    try:
        db._reply_result_sync(state)
    finally:
        db.consume_new, db.api, db.save_state, db.produce = _o
        db.time.time = real_time
    return threads, posts, state


def test_orphan_result_posts_to_fallback_thread():
    """브리지가 모르는 req-* 결과가 버려지지 않고 새 스레드로 게시된다."""
    st = {"requests": {}, "questions": {}, "result_offsets": {}, "replied_results": [],
          "result_msgs": {}, "result_threads": {}, "orphan_threads": {}, "channel_id": "PARENT"}
    threads, posts, st = _run_reply(
        st, [{"task_id": "req-appchat-1", "status": "done", "summary": "앱 채팅 결과"}], 1_800_000_000)
    check("⑦ orphan thread created", 1, len(threads))
    body_chans = [p["path"].split("/channels/")[1].split("/messages")[0]
                  for p in posts if "embeds" in (p.get("body") or {})]
    check("⑦ orphan result posted into new thread", True,
          bool(body_chans) and body_chans[0].startswith("TH-"))
    check("⑦ orphan_threads cached", True, bool(st.get("orphan_threads")))
    ptr = [p for p in posts if p["path"].startswith("/channels/PARENT/")
           and "content" in (p.get("body") or {}) and "<#" in (p["body"]["content"] or "")]
    check("⑦ pointer posted to parent", 1, len(ptr))


def test_orphan_same_task_three_results_one_thread():
    """같은 task 의 **서로 다른 결과 3건**은 스레드도 3개(결과 1건 = 스레드 1건).

    2026-12-12 승관님 "이렇게 앞으로 보내지마라": 예전엔 task_id 당 스레드 하나라 서로 다른
    결과가 한 스레드에 몰려 어느 요청인지 알 수 없었다. 이제 결과 레코드마다 스레드를 따로
    만들어 구분한다.
    """
    st = {"requests": {}, "questions": {}, "result_offsets": {}, "replied_results": [],
          "result_msgs": {}, "result_threads": {}, "orphan_threads": {}, "channel_id": "PARENT"}
    results = [{"task_id": "req-appchat-2", "status": "done", "summary": f"결과 {i}"} for i in range(3)]
    threads, posts, st = _run_reply(st, results, 1_800_000_000)
    check("⑦ three distinct results → three orphan threads", 3, len(threads))
    # 세 결과가 서로 다른 스레드로 게시돼야 한다(한 스레드에 몰리지 않음).
    body_chans = [p["path"].split("/channels/")[1].split("/messages")[0]
                  for p in posts if "embeds" in (p.get("body") or {})]
    check("⑦ each result posted to its own thread", 3, len(set(body_chans)))
    check("⑦ orphan_threads keyed per record (3 entries)", 3, len(st.get("orphan_threads") or {}))


def test_test_prefix_results_still_dropped():
    """test-/e2e- 접두사 결과는 여전히 버려진다(스레드 안 만든다)."""
    st = {"requests": {}, "questions": {}, "result_offsets": {}, "replied_results": [],
          "result_msgs": {}, "result_threads": {}, "orphan_threads": {}, "channel_id": "PARENT"}
    threads, posts, st = _run_reply(
        st, [{"task_id": "test-abc", "status": "done", "summary": "테스트"},
             {"task_id": "e2e-xyz", "status": "done", "summary": "e2e"}], 1_800_000_000)
    check("⑦ test/e2e create no thread", 0, len(threads))
    check("⑦ test/e2e post nothing", 0, len(posts))
    check("⑦ offsets still advance", 2, st["result_offsets"].get("0"))


def test_orphan_thread_created_once_across_polls():
    """폴이 나뉘어 같은 task 가 두 번 와도 orphan 스레드는 1개(상태 캐시)."""
    st = {"requests": {}, "questions": {}, "result_offsets": {}, "replied_results": [],
          "result_msgs": {}, "result_threads": {}, "orphan_threads": {}, "channel_id": "PARENT"}
    threads1, _p1, st = _run_reply(
        st, [{"task_id": "req-appchat-3", "status": "done", "summary": "1"}], 1_800_000_000)
    st["result_offsets"] = {}
    threads2, _p2, st = _run_reply(
        st, [{"task_id": "req-appchat-3", "status": "done", "summary": "2"}], 1_800_000_100)
    check("⑦ first poll created thread", 1, len(threads1))
    check("⑦ second poll reused (no new thread)", 0, len(threads2))


test_thread_fallback_message_gone()
test_thread_fallback_no_duplicate_on_retry_within_gone()
test_ack_posts_confirm_then_archives()
test_ack_non_thread_still_deletes_messages()
test_normalize_matches_label()
test_mark_answered_normalizes_and_flags()
test_mark_answered_unmatched_keeps_raw()
test_button_index_preserved_over_whitespace_collision()
test_mark_answered_button_index_preserved()
test_free_text_exact_label_before_whitespace()
test_free_text_multi_space_exact_match()
test_ack_confirm_post_failure_defers_archive()
test_ack_confirm_ok_archive_fail_keeps_ack_confirmed()
test_cached_thread_transient_failure_no_duplicate()
test_cached_thread_404_creates_new()
test_fallback_seeds_watermark()
test_orphan_result_posts_to_fallback_thread()
test_orphan_same_task_three_results_one_thread()
test_test_prefix_results_still_dropped()
test_orphan_thread_created_once_across_polls()

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
