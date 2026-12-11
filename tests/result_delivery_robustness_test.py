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

os.environ.setdefault("DISCORD_BOT_TOKEN", "test-token")
# #11: 셸 환경에 DISCORD_ASK_USER_ID 가 이미 다른 값으로 있어도 테스트가 흔들리지 않게
# 강제로 맞춘다(setdefault 는 기존 값을 보존해, 브리지가 fixture 글을 거부할 수 있었다).
os.environ["DISCORD_ASK_USER_ID"] = "1111"
os.environ.setdefault("DISCORD_DECISION_CHANNEL", "q-keyring")
os.environ.setdefault("RPK_BROKERS", "127.0.0.1:9092")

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

# #8: 워터마크 메시지가 삭제됐어도(== 로 못 맞춤) 숫자 id 로 at-or-below 에서 멈춘다.
# API 는 최신→오래된 순. 워터마크 "10" 은 사라졌고 9,8 이 그 아래다 → 11만 수집하고 멈춘다.
b8 = _B({"result_sweep_watermark": {"T8": "10"}})
_stub_recent([(200, [{"id": "12"}, {"id": "11"}, {"id": "9"}, {"id": "8"}])])
msgs8, complete8 = b8._recent_thread_messages("T8")
check("#8 워터마크 삭제돼도 그 위(11,12)만 수집", ["11", "12"], [m["id"] for m in msgs8])
check("#8 at-or-below 에서 정지 → complete", True, complete8)
# #8: 자릿수가 다른 id 도 정수 비교로 정확히(문자열 비교면 '9' > '10' 로 오판).
check("#8 _id_le 자릿수 다른 숫자 정확", True, db._id_le("9", "10"))
check("#8 _id_le 위 값은 거짓", False, db._id_le("11", "10"))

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
        if method == "POST" and path.endswith("/threads"):
            # 결과 스레드 생성(원 요청 메시지에 딸린 스레드).
            return 200, {"id": "TH-created"}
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
    post_script=[(500, {}), (500, {})],  # 첫 레코드: embed POST 실패(일시)
)
check("#5 뒤 레코드(결과2) 미처리", False,
      any("결과2" in (p.get("body", {}).get("content") or "") for p in posts5))
# #4: 일시 실패(5xx)엔 평문 폴백을 쓰지 않고 embed 재전달만 미룬다 → 시도는 embed 1회뿐.
check("#5 첫 레코드만 시도(embed 1회, 평문 폴백 없음)", 1, len(posts5))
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
plaintext7 = [p for p in posts7 if "content" in (p.get("body") or {}) and "embeds" not in (p.get("body") or {})]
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

# ---------------------------------------------------------------- 2차 리뷰 Major1: 롤백 시 지운 이어 조각 재전송
# 3조각으로 갈리는 본문: 0,1 성공 후 2 실패. 이어 조각 1 은 지우기 성공(재전송 대상), 0(첫)은 남김.
_long3 = "가나다라마바사 " * 3000
stM1 = _req_state()
# #12: 재시도 대상이 정확히 messages[1:] 인지 비교하려고 이번 호출이 만든 embed 묶음을 캡처한다.
_cap = {}
_orig_build = db._build_result_embeds


def _capture_build(*a, **k):
    out = _orig_build(*a, **k)
    _cap["messages"] = out
    return out


db._build_result_embeds = _capture_build
try:
    postsM1, deletesM1, _, stM1 = run_reply(
        stM1,
        [{"task_id": "req-P", "status": "done", "summary": _long3}],
        post_script=[(200, {"id": "m0"}), (200, {"id": "m1"}), (500, {})],  # 3번째 조각 실패
        delete_script=[(204, {}), (500, {})],  # 이어 조각 m1 삭제 성공 → 첫 메시지 m0 삭제 실패
    )
finally:
    db._build_result_embeds = _orig_build
pendM1 = stM1.get("pending_result_deliveries") or {}
check("Major1 pending 등록", 1, len(pendM1))
if pendM1:
    rec = list(pendM1.values())[0]
    msgs_full = _cap.get("messages") or []
    check("Major1 embed 3조각 이상", True, len(msgs_full) >= 3)
    # 지운 이어 조각(원 messages[1])부터 끝까지가 **정확히 순서대로** 재전송 대상이어야 한다
    # (첫 메시지 messages[0] 은 보존되므로 재전송에 없어야 한다).
    check("Major1 재전송 대상 = messages[1:] 정확 일치", msgs_full[1:], rec.get("unsent"))

# ---------------------------------------------------------------- 2차 리뷰 Major3: pending 레코드 만나면 파티션 정지
stM3 = _req_state()
# res:0:0 을 pending 으로 미리 심어 두고, 같은 파티션의 0:1 이 뒤따르게 한다.
stM3["pending_result_deliveries"] = {"res:0:0": {"part": "0", "nxt": 1, "key": "0:0",
                                                  "channel_id": "CH", "unsent": [[{"description": "x"}]],
                                                  "sent_ids": [], "created_at": NOW}}
postsM3, _, _, stM3 = run_reply(
    stM3,
    [{"task_id": "req-P", "status": "done", "summary": "r0"},
     {"task_id": "req-P", "status": "done", "summary": "r1"}],
    post_script=[(200, {"id": "x"})],
)
check("Major3 pending 레코드 재처리 안 함(0:1 도 미처리)", False,
      any("r1" in str(p.get("body")) for p in postsM3))
check("Major3 오프셋 미전진", {}, stM3.get("result_offsets") or {})

# ---------------------------------------------------------------- 2차 리뷰 Minor2: 불완전 스윕 durable 재발행 방지
class _SweepB:
    def __init__(self, state):
        self.state = state
        self.ingested = []
    _recent_thread_messages = db.Bridge._recent_thread_messages
    _sweep_parent_channel = db.Bridge._sweep_parent_channel
    sweep_channel = db.Bridge.sweep_channel
    def _ingest(self, ch, mid, text):
        self.ingested.append(mid)
        return True
    def _ingest_thread(self, ch, mid, text):
        self.ingested.append(mid)
        return True

# 워터마크는 있으나 페이지 상한(50) 미도달로 complete=False 가 되는 상황을 흉내: HTTP 오류 페이지.
bS = _SweepB({"channel_id": "PARENT", "result_threads": {"req-P": "TH"},
              "result_sweep_watermark": {"TH": "old"},
              "seen_messages": [], "result_sweep_seen": {}})
# _recent_thread_messages 를 스텁: 3개 사용자 글을 돌려주되 complete=False.
def _fake_recent(thread_id):
    return ([{"id": "u1", "author": {"id": "1111"}, "content": "a"},
             {"id": "u2", "author": {"id": "1111"}, "content": "b"},
             {"id": "u3", "author": {"id": "1111"}, "content": "c"}], False)
bS._recent_thread_messages = _fake_recent
# sweep_channel 의 1·2 단계 API 스텁(부모 채널/스레드 목록은 빈 응답).
db.api = lambda m, p, b=None: (200, [] if "/messages?limit=20" in p else ({} if "threads/active" in p else []))
db.save_state = lambda s: None
try:
    bS.sweep_channel()
finally:
    restore()
check("Minor2 1차 스윕 ingest 3건", 3, len(bS.ingested))
check("Minor2 불완전 → durable 스킵 목록 저장", True,
      bool((bS.state.get("result_sweep_seen") or {}).get("TH")))
check("Minor2 워터마크 미전진", "old", (bS.state.get("result_sweep_watermark") or {}).get("TH"))
# 2차 스윕: 같은 3건이 다시 와도 durable 목록으로 재발행 안 함.
bS.ingested = []
db.api = lambda m, p, b=None: (200, [] if "/messages?limit=20" in p else ({} if "threads/active" in p else []))
db.save_state = lambda s: None
try:
    bS.sweep_channel()
finally:
    restore()
check("Minor2 2차 스윕 재발행 0건(durable skip)", 0, len(bS.ingested))

# ---------------------------------------------------------------- #9 gap 중 gateway-seen ID 를 seen_here 에 유지
# 전역 seen_messages 에만 있던 id(u2)를 스윕이 건너뛰어도 seen_here 에 남겨, 500개 캐시에서
# 밀려난 뒤 같은 갭이 다시 읽혀도 재발행되지 않아야 한다.
bS9 = _SweepB({"channel_id": "PARENT", "result_threads": {"req-P": "TH"},
               "result_sweep_watermark": {"TH": "old"},
               "seen_messages": ["u2"], "result_sweep_seen": {}})  # u2 는 이미 gateway 가 봄


def _fake_recent9(thread_id):
    return ([{"id": "u1", "author": {"id": "1111"}, "content": "a"},
             {"id": "u2", "author": {"id": "1111"}, "content": "b"}], False)


bS9._recent_thread_messages = _fake_recent9
db.api = lambda m, p, b=None: (200, [] if "/messages?limit=20" in p else ({} if "threads/active" in p else []))
db.save_state = lambda s: None
try:
    bS9.sweep_channel()
finally:
    restore()
# u1 만 새로 ingest, u2 는 전역 캐시에 있어 스킵되지만 seen_here 에는 남아야 한다.
check("#9 전역 캐시 id(u2) 스킵 → ingest 1건(u1)", ["u1"], bS9.ingested)
check("#9 건너뛴 u2 도 seen_here 에 보존", True,
      "u2" in ((bS9.state.get("result_sweep_seen") or {}).get("TH") or []))
# 전역 캐시에서 u2 가 밀려난 뒤 같은 갭을 다시 스윕해도 u2 는 재발행되지 않는다.
bS9.state["seen_messages"] = []   # 전역 캐시 eviction 흉내
bS9.ingested = []
db.api = lambda m, p, b=None: (200, [] if "/messages?limit=20" in p else ({} if "threads/active" in p else []))
db.save_state = lambda s: None
try:
    bS9.sweep_channel()
finally:
    restore()
check("#9 캐시 eviction 후에도 u2 재발행 없음(seen_here)", 0, len([m for m in bS9.ingested if m == "u2"]))

# ---------------------------------------------------------------- PR #28 리뷰 Major 재수정:
# 부모 채널 복구 스캔이 "중단·재개·중복 없이 모든 메시지를 정확히 한 번씩" 본다.
class _ChanB:
    def __init__(self, state, fail_ids=None):
        self.state = state
        self.ingested = []
        self.fail_ids = set(fail_ids or [])  # 발행 실패를 흉내낼 id
    _sweep_parent_channel = db.Bridge._sweep_parent_channel
    sweep_channel = db.Bridge.sweep_channel
    def _ingest(self, ch, mid, text):
        if mid in self.fail_ids:
            return False
        self.ingested.append(mid)
        return True
    def _ingest_thread(self, ch, mid, text):
        return True


def _chan_api_factory(msgs_newest_first, by_before=None):
    """부모 채널 메시지 GET 을 실제 Discord 처럼 흉내.

    msgs_newest_first: 최신순 전체 메시지. `before=X` 면 X 보다 작은 id 들을 최신순으로
    PARENT_SWEEP_PAGE_LIMIT 개 돌려준다(슬라이스). by_before 로 특정 before 를 덮어쓸 수 있다.
    """
    order = sorted(msgs_newest_first, key=lambda m: int(m["id"]), reverse=True)  # 최신순
    lim = db.PARENT_SWEEP_PAGE_LIMIT

    def _api(method, path, body=None):
        if method == "GET" and "/threads/active" in path:
            return 200, {"threads": []}
        if method == "GET" and "/messages" in path:
            if "before=" in path:
                b = path.split("before=")[1].split("&")[0]
                if by_before is not None and b in by_before:
                    return 200, by_before[b]
                older = [m for m in order if int(m["id"]) < int(b)]
                return 200, older[:lim]
            return 200, order[:lim]
        return 200, {}
    return _api


def _usr(mid):
    return {"id": mid, "author": {"id": "1111"}, "content": f"req {mid}"}


def _bot(mid):
    return {"id": mid, "author": {"id": "9999", "bot": True}, "content": ""}


# (A) 페이지 한도에 걸린 뒤 다음 폴에서 이어서 스캔되어 놓친 요청이 발견된다 (리뷰 Major 1).
# watermark=100, 놓친 요청 101, 그 뒤 봇 200개(102..301). 10페이지(20개)=200개만 담기므로
# 1폴은 102..301 만 보고 101 은 못 본다. 커서를 보존해 2폴에서 101 까지 이어 읽어야 한다.
all_msgs = [_bot(str(102 + i)) for i in range(200)] + [_usr("101")]  # 102..301 봇 + 101 사용자
# by_before 없이 슬라이스로: 10페이지(20개)=200개면 102..301 만 담기고 101 은 11페이지째.
bA = _ChanB({"channel_id": "PARENT",
             "parent_sweep_watermark": {"PARENT": "100"},
             "seen_messages": [], "result_threads": {}, "questions": {}})
db.api = _chan_api_factory(all_msgs)
db.save_state = lambda s: None
try:
    bA.sweep_channel()  # 1폴: 10페이지 소진, 101 못 봄
    first_ingest = list(bA.ingested)
    # 커서·상한·워터마크 보존 확인
    cur = (bA.state.get("parent_sweep_cursor") or {}).get("PARENT")
    up = (bA.state.get("parent_sweep_upper") or {}).get("PARENT")
    wm1 = (bA.state.get("parent_sweep_watermark") or {}).get("PARENT")
    bA.sweep_channel()  # 2폴: 커서에서 재개 → 101 발견
finally:
    restore()
check("PR28-A 1폴은 101 못 봄(페이지 한도)", True, "101" not in first_ingest)
check("PR28-A 1폴 후 커서 보존됨", True, bool(cur))
check("PR28-A 1폴 후 워터마크 미전진", "100", wm1)
check("PR28-A 2폴에서 이어서 101 발견", True, "101" in bA.ingested)
check("PR28-A 완료 후 워터마크 전진(상한)", "301",
      (bA.state.get("parent_sweep_watermark") or {}).get("PARENT"))

# (B) 빈 채널에서 첫 요청을 놓쳐도 다음 폴에서 발견된다 (리뷰 Minor 2).
# 첫 스캔에서 채널이 비었으면 "0" 센티넬을 저장. 다음 폴에 첫 요청 U 가 오면 기준선으로
# 흡수되지 않고 발행돼야 한다.
bB = _ChanB({"channel_id": "PARENT", "seen_messages": [],
             "result_threads": {}, "questions": {}})
# 1폴: 채널 비었음(limit=1 → [])
db.api = _chan_api_factory([])
db.save_state = lambda s: None
try:
    bB.sweep_channel()
    wmB = (bB.state.get("parent_sweep_watermark") or {}).get("PARENT")
finally:
    restore()
check("PR28-B 빈 채널 init 마커 0", "0", wmB)
# 2폴: 첫 요청 U(id 500) 등장. 상한 없음 → 상한=500 으로 스캔, 워터마크 0 위라 발행.
bB.state.setdefault("seen_messages", [])
db.api = _chan_api_factory([_usr("500")], {"500": []})
db.save_state = lambda s: None
try:
    bB.sweep_channel()
finally:
    restore()
check("PR28-B 빈 채널 후 첫 요청 발견", True, "500" in bB.ingested)

# (C) 발행 실패 + 캐시 축출 상황에서도 중복 발행 없이 재시도된다 (리뷰 Minor 3).
# 요청 101 실패, 102 성공 → 워터마크 100 유지, accepted 에 102 보존. seen_messages 가
# 비워져도(축출 흉내) 102 는 accepted 로 재발행 안 됨, 101 은 재시도돼 성공.
bC = _ChanB({"channel_id": "PARENT",
             "parent_sweep_watermark": {"PARENT": "100"},
             "seen_messages": [], "result_threads": {}, "questions": {}},
            fail_ids={"101"})
# 페이지: 최신순 102(성공 예정), 101(실패 예정). before 없음 → [102,101] 최신순.
page1 = [_usr("102"), _usr("101")]
db.api = _chan_api_factory(page1, {"102": []})
db.save_state = lambda s: None
try:
    bC.sweep_channel()  # 1폴: 102 성공, 101 실패 → 같은 페이지 재개 대기
finally:
    restore()
check("PR28-C 1폴 102 성공 발행", True, "102" in bC.ingested)
check("PR28-C 1폴 101 미발행", False, "101" in bC.ingested)
check("PR28-C accepted 에 102 보존", True,
      "102" in ((bC.state.get("parent_sweep_accepted") or {}).get("PARENT") or []))
check("PR28-C 워터마크 미전진(실패)", "100",
      (bC.state.get("parent_sweep_watermark") or {}).get("PARENT"))
# seen_messages 축출 흉내 + 101 이 이제 성공.
bC.state["seen_messages"] = []
bC.fail_ids = set()  # 101 이제 성공
bC.ingested = []
db.api = _chan_api_factory(page1, {"102": []})
db.save_state = lambda s: None
try:
    bC.sweep_channel()  # 2폴: 102 는 accepted 로 스킵, 101 재시도 성공
finally:
    restore()
check("PR28-C 2폴 102 중복 발행 안 함", False, "102" in bC.ingested)
check("PR28-C 2폴 101 재시도 성공", True, "101" in bC.ingested)

print("----")
print(f"RESULT: pass={pass_n} fail={fail_n}")
sys.exit(0 if fail_n == 0 else 1)
