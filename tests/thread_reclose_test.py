#!/usr/bin/env python3
"""회귀: 정리된 질문 스레드가 다시 열리면(re-archive) 다시 접는다 (broker/discord 불필요).

2026-12-19 승관님 "스레드 완료했으면 좀 닫지?" — 원인은 두 가지였다.
  ① 채널 스윕이 스레드 스타터(type 18) 메시지를 지우면 Discord 가 그 스레드를
     unarchive(활성) 상태로 돌려놓는다. cleaned=True 인 질문은 cleanup_threads 가
     건너뛰므로 영영 열린 채 남는다.
  ② cleaned 스레드로 늦은 결과를 답장할 때 열기만 하고 다시 cleaned 로 돌려놓지 않아
     같은 일이 반복된다.
  ③ sweep_channel 의 미답 스레드 백업 경로가 `/channels/{id}/threads/active`(Discord 에
     없는 엔드포인트, 404)를 불러 늘 비어 있었다 → 길드 엔드포인트로 고치고 부모로 거른다.
"""
import importlib.util
import os
import sys
import types
import time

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


def snowflake(ts_ms: int) -> str:
    return str((ts_ms - 1420070400000) << 22)


NOW_MS = int(time.time() * 1000)
OLD = snowflake(NOW_MS - 5 * 86400 * 1000)   # 5일 전
RECENT = snowflake(NOW_MS - 60 * 1000)      # 1분 전

_orig_api = db.api
_orig_save = db.save_state
_orig_guild = db.GUILD


def run_sweep(state, active_threads, ch="PARENT"):
    archived = []

    def fake_api(method, path, body=None):
        if method == "GET" and "/guilds/" in path and path.endswith("/threads/active"):
            return 200, {"threads": active_threads}
        if method == "PATCH" and "/channels/" in path:
            archived.append(path.rsplit("/", 1)[-1])
            return 200, {}
        return 200, {}

    db.api = fake_api
    db.save_state = lambda s: None
    db.GUILD = "G"
    try:
        db.sweep_orphan_threads(state, ch)
    finally:
        db.api = _orig_api
        db.save_state = _orig_save
        db.GUILD = _orig_guild
    return archived


# ① cleaned 질문 스레드가 활성으로 돌아왔고 마지막 글이 오래됐으면 다시 아카이브
st = {"questions": {"q1": {"thread_id": "T-CLEANED", "answered": True, "cleaned": True}},
      "result_threads": {}, "orphan_threads": {}}
act = [{"id": "T-CLEANED", "parent_id": "PARENT", "last_message_id": OLD}]
check("① re-archive cleaned active thread", ["T-CLEANED"], run_sweep(st, act))

# ② 방금 다시 열린(최근 글) cleaned 스레드는 유예 안이면 건드리지 않는다
act2 = [{"id": "T-CLEANED", "parent_id": "PARENT", "last_message_id": RECENT}]
check("② recent activity in cleaned thread → leave it", [], run_sweep(st, act2))

# ③ 미답·진행 중 질문 스레드(cleaned=False)는 보존
st3 = {"questions": {"q2": {"thread_id": "T-LIVE", "answered": False, "cleaned": False}},
       "result_threads": {}, "orphan_threads": {}}
act3 = [{"id": "T-LIVE", "parent_id": "PARENT", "last_message_id": OLD}]
check("③ live question thread kept", [], run_sweep(st3, act3))

# ④ 다른 시스템(parent != q-keyring) 스레드는 절대 건드리지 않는다
act4 = [{"id": "T-OTHER", "parent_id": "OTHER-PARENT", "last_message_id": OLD}]
check("④ other-system thread untouched", [], run_sweep(st, act4))

# ⑤ 옛 고아 스레드(questions 에 없음·오래됨)는 그대로 아카이브(기존 동작)
act5 = [{"id": OLD, "parent_id": "PARENT", "last_message_id": OLD}]
check("⑤ orphan thread still archived", [OLD], run_sweep({"questions": {}, "result_threads": {},
                                                         "orphan_threads": {}}, act5))

# ⑥ cleaned 스레드로 늦은 결과를 답장하면 cleaned 를 내려 다시 접히게 한다
_orig_consume_new = db.consume_new
_orig_archive = db.archive_thread
_orig_time = db.time.time
try:
    state6 = {"requests": {}, "result_offsets": {}, "replied_results": [], "result_msgs": {},
              "channel_id": "PARENT",
              "questions": {"req-late": {"task_id": "req-late", "thread_id": "T-LATE",
                                         "parent_id": "PARENT", "channel_id": "T-LATE",
                                         "message_id": "q", "num": 7, "title": "late",
                                         "answered": True, "cleaned": True}}}
    now = 1_800_000_000
    db.consume_new = lambda topic, offs: [{"partition": 0, "offset": 0,
                                           "parsed": {"task_id": "req-late", "status": "done",
                                                      "summary": "늦은 결과"}}]
    db.api = lambda m, p, b=None: (200, {"id": "msg"})
    db.save_state = lambda s: None
    db.time.time = lambda: now
    db._reply_result_sync(state6)
    q = state6["questions"]["req-late"]
    check("⑥ late result un-marks cleaned", False, q.get("cleaned"))
    check("⑥ late result sets cleanup_due", now + db.THREAD_CLEANUP_SECS, q.get("cleanup_due"))
    archived = []
    db.archive_thread = lambda s, tid: (archived.append(tid), True)[1]
    db.time.time = lambda: now + db.THREAD_CLEANUP_SECS + 1
    db.cleanup_threads(state6)
    check("⑥ cleanup_threads archives it again", ["T-LATE"], archived)
finally:
    db.consume_new = _orig_consume_new
    db.archive_thread = _orig_archive
    db.api = _orig_api
    db.save_state = _orig_save
    db.time.time = _orig_time

# ⑦ sweep_channel 의 미답 스레드 백업 조회는 채널이 아니라 길드 엔드포인트를 쓴다(404 회피)
paths = []


class FakeBridge:
    def __init__(self):
        self.state = {"channel_id": "PARENT", "questions": {}}

    def _sweep_parent_channel(self, ch):
        pass

    _thread_rid = None


def fake_api7(method, path, body=None):
    paths.append((method, path))
    if method == "GET" and path.endswith("/threads/active"):
        return 200, {"threads": [{"id": "T-Q", "parent_id": "PARENT"},
                                 {"id": "T-OTHER", "parent_id": "OTHER"}]}
    return 200, []


bridge = FakeBridge()
bridge._thread_rid = lambda tid: None
db.api = fake_api7
db.save_state = lambda s: None
db.GUILD = "G"
try:
    # 결과 스레드 스윕 부분은 비워 상태를 최소로 유지한다
    db.Bridge.sweep_channel(bridge)
finally:
    db.api = _orig_api
    db.GUILD = _orig_guild
check("⑦ uses guild active-threads endpoint", True,
      any("/guilds/G/threads/active" in p for _, p in paths))
check("⑦ no /channels/.../threads/active call", False,
      any(p.startswith("/channels/") and p.endswith("/threads/active") for _, p in paths))

print(f"\n{pass_n} passed, {fail_n} failed")
sys.exit(1 if fail_n else 0)
