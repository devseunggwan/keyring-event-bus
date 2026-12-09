#!/usr/bin/env python3
"""스레드 글 입구 회귀 테스트 (브로커/디스코드 없이 돈다).

배경: 디스코드 결과/작업 스레드에 이어 쓴 사용자 글이 `on_message` 의 어느 분기에도
안 걸려 **조용히 버려지던** 결함을 고쳤다. 이 테스트는 그 경로를 고정한다.

검증:
1) 결과 스레드에 이어 쓴 글 → orchestration.tasks 에 `<부모>-followup-<msg_id>` 로 발행,
   context.parent_task_id 로 계보가 남는다.
2) 부모 요청을 못 찾는 스레드 글도 버리지 않고 새 요청(req-<msg_id>)으로 발행한다.
3) 결정 질문 스레드의 자유 문장 답은 지금처럼 decisions 토픽으로 간다(회귀 방지).
4) 부모 채널(q-keyring) 글은 지금처럼 새 요청(req-<msg_id>)으로 발행된다.
5) 다른 시스템 스레드 글은 발행하지 않는다(건드리지 않음).

실행: python3 tests/test_thread_ingest.py
"""
import json
import os
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

# 브리지가 import 시점에 환경변수를 읽는다. 테스트용 값으로 고정(토큰은 비워 둔다).
os.environ.setdefault("DISCORD_BOT_TOKEN", "test-token")
os.environ.setdefault("DISCORD_ASK_USER_ID", "1111")
os.environ.setdefault("DISCORD_DECISION_CHANNEL", "q-keyring")
os.environ.setdefault("RPK_BROKERS", "127.0.0.1:9092")

import discord_bridge as db  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok   - {name}")
    else:
        print(f"FAIL - {name} {detail}")
        FAILS.append(name)


class Harness:
    """브리지 인스턴스를 브로커/디스코드 없이 돌린다."""

    def __init__(self, state: dict):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(state, self.tmp)
        self.tmp.close()
        self.produced = []
        self.api_calls = []

        # 모듈 전역 대체(브리지 인스턴스가 쓰는 실제 함수들)
        self._orig = {
            "STATE_PATH": db.STATE_PATH,
            "produce": db.produce,
            "api": db.api,
            "save_state": db.save_state,
        }
        db.STATE_PATH = self.tmp.name
        db.produce = self._fake_produce
        db.api = self._fake_api
        db.save_state = lambda s: None  # 디스크 쓰기 생략(테스트는 메모리 상태로 판정)
        self.bridge = db.Bridge()

    def _fake_produce(self, topic, payload):
        self.produced.append((topic, payload))
        return True  # #10: 발행 성공 반환(실패 시 False 로 바꿔 재시도 경로를 검증)

    def _fake_api(self, method, path, body=None):
        self.api_calls.append((method, path))
        # 스레드 채널 조회: parent_id 를 주도록 테스트가 세팅한 맵을 본다.
        if method == "GET" and path.startswith("/channels/") and "/messages" not in path:
            cid = path.split("/")[2]
            parent = getattr(self, "thread_parents", {}).get(cid)
            if parent:
                return 200, {"id": cid, "type": 11, "parent_id": parent}
            return 200, {"id": cid, "type": 0}
        return 200, {"id": "999"}

    def tasks(self):
        return [p for (t, p) in self.produced if t == "orchestration.tasks"]

    def decisions(self):
        return [p for (t, p) in self.produced if t == "orchestration.decisions"]

    def close(self):
        db.STATE_PATH = self._orig["STATE_PATH"]
        db.produce = self._orig["produce"]
        db.api = self._orig["api"]
        db.save_state = self._orig["save_state"]
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass


CH = "1000000000000000001"        # q-keyring 부모 채널
RESULT_THREAD = "2000000000000000002"
FOREIGN_THREAD = "3000000000000000003"
PARENT_TASK = f"req-{RESULT_THREAD}"   # 결과 스레드가 속한 부모 요청


def base_state():
    return {
        "channel_id": CH,
        "questions": {},
        "requests": {
            PARENT_TASK: {"channel_id": CH, "message_id": RESULT_THREAD,
                          "title": "브레인스토밍", "created_at": 1},
        },
        "result_threads": {PARENT_TASK: RESULT_THREAD},
        "seen_messages": [],
    }


def msg(cid, mid, text, bot=False, uid="1111"):
    return {"id": mid, "channel_id": cid, "content": text,
            "author": {"id": uid, "bot": bot}}


# ---------------------------------------------------------------- 1) 결과 스레드 후속
h = Harness(base_state())
h.on_message = None
h.bridge.on_message(msg(RESULT_THREAD, "5000000000000000005",
                        "각각 진행하고 pr 머지는 squash merge로 해야 합니다"))
tasks = h.tasks()
check("1a 결과 스레드 글 → task 1건 발행", len(tasks) == 1, tasks)
if tasks:
    p = tasks[0]
    check("1b 후속 task_id 형식", p["task_id"] == f"{PARENT_TASK}-followup-5000000000000000005", p["task_id"])
    check("1c context.parent_task_id 계보", (p.get("context") or {}).get("parent_task_id") == PARENT_TASK, p.get("context"))
    check("1d goal 에 원문 보존", "squash merge" in p.get("goal", ""), p.get("goal"))
    check("1e source 표시", p.get("source") == "discord-thread", p.get("source"))
check("1f decisions 토픽엔 안 감(질문 답 아님)", len(h.decisions()) == 0, h.decisions())
h.close()


# ---------------------------------------------------------------- 2) 부모 못 찾는 스레드 → 새 요청
st = base_state()
st["requests"] = {}
st["result_threads"] = {}
h = Harness(st)
h.thread_parents = {RESULT_THREAD: CH}  # 우리 채널 소속 스레드지만 부모 요청 추적 없음
h.bridge.on_message(msg(RESULT_THREAD, "6000000000000000006", "이것도 처리해 주세요"))
tasks = h.tasks()
check("2a 부모 못 찾아도 유실 없음(task 1건)", len(tasks) == 1, tasks)
if tasks:
    check("2b 새 요청 task_id", tasks[0]["task_id"] == "req-6000000000000000006", tasks[0]["task_id"])
h.close()


# ---------------------------------------------------------------- 3) 결정 질문 스레드 답 유지
st = base_state()
QT = "7000000000000000007"
st["questions"] = {"q-1": {"thread_id": QT, "message_id": "7000000000000000008",
                           "channel_id": QT, "num": 100001, "task_id": "req-q",
                           "answered": False, "options": [], "created_at": 1}}
h = Harness(st)
h.thread_parents = {QT: CH}
h.bridge.on_message(msg(QT, "7000000000000000009", "A안으로 하겠습니다"))
dec = h.decisions()
check("3a 결정 스레드 답 → decisions 1건", len(dec) == 1, dec)
if dec:
    check("3b 답 내용", dec[0].get("decision") == "A안으로 하겠습니다", dec[0].get("decision"))
check("3c 결정 스레드 답은 task 로 안 감(회귀 방지)", len(h.tasks()) == 0, h.tasks())
h.close()


# ---------------------------------------------------------------- 4) 부모 채널 글 → 새 요청
h = Harness(base_state())
h.bridge.on_message(msg(CH, "8000000000000000008", "새 작업 부탁합니다"))
tasks = h.tasks()
check("4a 부모 채널 글 → task 1건", len(tasks) == 1, tasks)
if tasks:
    check("4b 새 요청 task_id", tasks[0]["task_id"] == "req-8000000000000000008", tasks[0]["task_id"])
h.close()


# ---------------------------------------------------------------- 5) 다른 시스템 스레드 무시
st = base_state()
st["requests"] = {}
st["result_threads"] = {}
h = Harness(st)
h.thread_parents = {FOREIGN_THREAD: "9999999999999999999"}  # 우리 채널이 아닌 부모
h.bridge.on_message(msg(FOREIGN_THREAD, "9000000000000000009", "다른 시스템 글"))
check("5a 다른 시스템 스레드 글은 발행 안 함", len(h.tasks()) == 0, h.tasks())
h.close()


# ---------------------------------------------------------------- 6) 봇 글/타인 글 무시
h = Harness(base_state())
h.bridge.on_message(msg(RESULT_THREAD, "1111111111111111111", "봇 글", bot=True))
h.bridge.on_message(msg(RESULT_THREAD, "2222222222222222222", "타인 글", uid="9999"))
check("6a 봇·타인 글은 발행 안 함", len(h.tasks()) == 0, h.tasks())
h.close()


# ---------------------------------------------------------------- 7) #10 발행 실패 시 미기록·재시도
h = Harness(base_state())
_fail_mid = "7000000000000000007"
# produce 가 실패(False)하도록 잠시 바꾼다.
_orig_fake = h._fake_produce


def _failing_produce(topic, payload):
    _orig_fake(topic, payload)
    return False


db.produce = _failing_produce
try:
    h.bridge.on_message(msg(RESULT_THREAD, _fail_mid, "발행 실패할 후속"))
finally:
    db.produce = h._fake_produce
# 발행은 시도됐지만 성공하지 않았으니 seen 에 기록되면 안 된다(다음 폴 재시도 대상).
check("7a 발행 실패 → seen_messages 에 미기록", _fail_mid not in (h.bridge.state.get("seen_messages") or []),
      h.bridge.state.get("seen_messages"))
# 같은 메시지를 다시 넣으면(발행 성공으로 바뀐 뒤) 정상 발행된다 = 재시도가 실제로 된다.
_before = len(h.tasks())
h.bridge.on_message(msg(RESULT_THREAD, _fail_mid, "발행 실패할 후속"))
check("7b 재시도 시 정상 발행", len(h.tasks()) == _before + 1, h.tasks())
check("7c 성공 후 seen 에 기록", _fail_mid in (h.bridge.state.get("seen_messages") or []),
      h.bridge.state.get("seen_messages"))
h.close()


if FAILS:
    print(f"\nFAILED: {len(FAILS)} check(s): {FAILS}")
    sys.exit(1)
print("\nALL OK (thread ingest)")
