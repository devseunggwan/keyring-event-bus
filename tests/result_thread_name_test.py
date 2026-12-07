#!/usr/bin/env python3
"""결과 스레드 이름이 task_id 가 아니라 요청 주제가 되게 하는 회귀 테스트.

다루는 결함:
  결과 스레드 이름이 `결과 {task_id}` 로 만들어져 승관님이 보는 스레드 제목이
  `결과 req-1579273545815560334` 처럼 나왔다(주제가 안 보임).

검증(순수 함수만, discord/broker 불필요):
  A. _result_thread_name: 요청 원문 제목이 있으면 그것이 이름이 된다
  B. _result_thread_name: 원문 제목이 없고 task 제목이 있으면 그것이 이름이 된다
  C. _result_thread_name: 둘 다 없으면 `결과 {tid}` 폴백
  D. _clean_thread_name: 60자 초과·줄바꿈·멘션(#,@) 문자가 정리된다
  E. _clean_thread_name: 첫 문장까지만 남기고 물음표/느낌표는 유지
  F. _task_title_from_queue: dispatch.queue.jsonl 에서 title 을 찾는다(없으면 None)
"""
import importlib.util
import json
import os
import sys
import tempfile
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# discord_bridge 는 게이트웨이용 `websockets` 를 최상단에서 import 한다. 이 테스트는
# 순수 로직만 검증하므로 게이트웨이 의존성 없이 돌아야 한다(필수 체크가 미선언
# 의존성으로 깨지지 않게). 없으면 import 만 스텁으로 채운다.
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
        print(f"PASS | {name} | expected={expected!r} actual={actual!r}")
        pass_n += 1
    else:
        print(f"FAIL | {name} | expected={expected!r} actual={actual!r}")
        fail_n += 1


# ---- A. 요청 원문 제목이 이긴다 ----
check("A 원문 제목 사용",
      "DE·FDE 공고 주간 스크리닝 리포트를 만들어줘",
      db._result_thread_name("req-1579", "DE·FDE 공고 주간 스크리닝 리포트를 만들어줘",
                             "task title 무시됨"))

# ---- B. 원문이 없고 task 제목이 있으면 그것 ----
check("B 원문 없음 → task 제목",
      "디스코드 결과 스레드 제목 수정",
      db._result_thread_name("req-1579", "", "디스코드 결과 스레드 제목 수정"))
check("B 원문 공백 → task 제목",
      "디스코드 결과 스레드 제목 수정",
      db._result_thread_name("req-1579", "   ", "디스코드 결과 스레드 제목 수정"))

# ---- C. 둘 다 없으면 폴백 ----
check("C 둘 다 없음 → 폴백", "결과 req-1579", db._result_thread_name("req-1579", None, None))
check("C 둘 다 공백 → 폴백", "결과 req-1579", db._result_thread_name("req-1579", "  ", "  "))
# 후보가 task_id 그 자체면(dispatcher 의 synthetic title) 폴백으로 넘어간다.
check("C 후보==tid → 폴백", "결과 req-1579", db._result_thread_name("req-1579", "req-1579", None))
check("C task_title==tid → 폴백", "결과 req-1579", db._result_thread_name("req-1579", "", "req-1579"))

# ---- D. 정리 규칙: 줄바꿈·멘션·공백 ----
check("D 줄바꿈 접기", "첫 줄 둘째 줄", db._clean_thread_name("첫 줄\n둘째 줄"))
check("D 멘션 문자 제거", "공지 확인 @here 없음".replace("@", ""),
      db._clean_thread_name("공지 확인 @here 없음"))
check("D 샵 제거", "이슈 42 처리", db._clean_thread_name("이슈 #42 처리"))
check("D 연속 공백 접기", "a b c", db._clean_thread_name("a   b\t\tc"))
check("D 빈 문자열", "", db._clean_thread_name("   \n  "))

# ---- E. 길이 제한 + 문장 경계 ----
long1 = "이건 아주 긴 요청입니다. " + "추가 설명이 계속 이어집니다 " * 10
check("E 첫 문장까지만", "이건 아주 긴 요청입니다.", db._clean_thread_name(long1))
long_q = "이 요청이 왜 이렇게 됐는지 정말 궁금합니다 진짜로? " + "뒤에 다른 설명이 계속 이어집니다 " * 8
check("E 물음표 유지(길면 첫 문장)", "이 요청이 왜 이렇게 됐는지 정말 궁금합니다 진짜로?",
      db._clean_thread_name(long_q))
long_e = "빨리 처리해 주세요 정말 급합니다 제발! " + "뒤에 다른 설명이 계속 이어집니다 " * 8
check("E 느낌표 유지(길면 첫 문장)", "빨리 처리해 주세요 정말 급합니다 제발!",
      db._clean_thread_name(long_e))
no_punct = "가" * 80
check("E 문장경계 없으면 60자 절단", "가" * 60, db._clean_thread_name(no_punct))
# 문장 경계가 없고 공백이 있으면 단어 중간에서 끊기지 않게 마지막 공백 앞에서 자른다.
words = "너가 컨텍스트가 너무 많이 쌓이면 성능이 안좋으니까 토큰 총량을 정하고 일정량이 지나면 사이드 채팅을 새로 생성하고 인수인계를 해야합니다"
cut_words = db._clean_thread_name(words)
check("E 단어 경계 절단(공백 앞)", True,
      len(cut_words) <= 60 and not cut_words.endswith("새로") and words.startswith(cut_words))
check("E 단어 경계 절단 결과", "너가 컨텍스트가 너무 많이 쌓이면 성능이 안좋으니까 토큰 총량을 정하고 일정량이 지나면 사이드 채팅을", cut_words)
# 60자 정확히는 그대로, 61자는 60자로
check("E 60자 그대로", "나" * 60, db._clean_thread_name("나" * 60))
check("E 61자 절단", "나" * 60, db._clean_thread_name("나" * 61))

# ---- F. dispatch.queue.jsonl 에서 task title ----
tmpd = tempfile.mkdtemp()
old_root = db.ROOT
db.ROOT = tmpd
os.makedirs(os.path.join(tmpd, "state"), exist_ok=True)
with open(os.path.join(tmpd, "state", "dispatch.queue.jsonl"), "w", encoding="utf-8") as f:
    f.write(json.dumps({"task_id": "req-1", "title": "첫 제목"}) + "\n")
    f.write(json.dumps({"task_id": "req-2", "title": "다른 작업"}) + "\n")
    f.write(json.dumps({"task_id": "req-1", "title": "갱신된 제목"}) + "\n")
check("F 큐에서 찾기(마지막 우선)", "갱신된 제목", db._task_title_from_queue("req-1"))
check("F 큐에 없으면 None", None, db._task_title_from_queue("req-없음"))
# synthetic title(task_id 와 같음)은 무시 → 앞선 진짜 제목이 남는다.
with open(os.path.join(tmpd, "state", "dispatch.queue.jsonl"), "w", encoding="utf-8") as f:
    f.write(json.dumps({"task_id": "req-9", "title": "진짜 제목"}) + "\n")
    f.write(json.dumps({"task_id": "req-9", "title": "req-9"}) + "\n")
check("F synthetic title 무시", "진짜 제목", db._task_title_from_queue("req-9"))
# synthetic title 만 있으면 None(폴백으로).
with open(os.path.join(tmpd, "state", "dispatch.queue.jsonl"), "w", encoding="utf-8") as f:
    f.write(json.dumps({"task_id": "req-8", "title": "req-8"}) + "\n")
check("F synthetic 만 있으면 None", None, db._task_title_from_queue("req-8"))
os.remove(os.path.join(tmpd, "state", "dispatch.queue.jsonl"))
check("F 파일 없으면 None", None, db._task_title_from_queue("req-1"))
db.ROOT = old_root

print(f"\n{pass_n} passed, {fail_n} failed")
sys.exit(1 if fail_n else 0)
