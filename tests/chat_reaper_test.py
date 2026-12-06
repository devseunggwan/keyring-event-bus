#!/usr/bin/env python3
"""chat_reaper.py 회귀 테스트 — 브로커 없이 파일 입력으로 held/ready 판정을 검증한다.

핵심 결함(2026-12-06): 한 채팅에 task 가 여럿 물릴 때, task A(done) 결과만 보고 그 채팅을
ready 로 올려 **아직 진행 중인 task B 의 살아 있는 세션**을 지울 뻔했다. 이제는 그 채팅에
걸린 모든 task 가 끝나야 ready 다.

시나리오:
  (a) done 하나 + 같은 채팅에 진행 중 하나 → held (active-task:<B>)
  (b) done 만 → ready
  (c) test 접두만 → ready (test task 는 다른 채팅을 held 로 만들지 않는다)
  (d) closed 기록 있음(chat_closed) → ready 에서 빠짐(이미 정리됨)
  (e) test 접두 task 가 같은 채팅에 진행 중이어도 held 아님(오탐 방지)
  (f) placeholder chat_id → ready/held 어디에도 없음
  (g) 보호 채팅(콘솔) → held(protected)
  (h) needs_user → held
  (i) status=answered-* 로 종료된 sibling 은 활성으로 안 침 → ready
  (j) dispatched 매핑 우선: 결과 chat_id 가 콘솔이어도 dispatched 가 작업채팅이면 그쪽으로 판정
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
spec = importlib.util.spec_from_file_location(
    "chat_reaper", os.path.join(ROOT, "scripts", "chat_reaper.py"))
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)

CONSOLE = "fcef37cf-8f8e-4e88-94a4-775c702ce141"

passed = failed = 0


def check(name, expected, actual):
    global passed, failed
    if expected == actual:
        print(f"PASS | {name} | expected={expected}")
        passed += 1
    else:
        print(f"FAIL | {name} | expected={expected} actual={actual}")
        failed += 1


def run(dispatched, results, closed=None):
    """dispatched: list of record dicts. results: {task_id: result dict}.
    closed: list of chat_closed records. Returns (ready, held)."""
    task_to_rec, chat_to_tasks = {}, {}
    # build_dispatch_index 와 같은 규칙으로 색인을 만든다(나중 줄 우선).
    for r in dispatched:
        task_to_rec[r["task_id"]] = r
    chat_to_tasks = {}
    for tid, r in task_to_rec.items():
        if reaper.is_test(tid):
            continue
        cid = r.get("chat_id")
        if not cid or reaper.is_placeholder_chat(cid):
            continue
        chat_to_tasks.setdefault(cid, []).append(tid)
    closed_tasks = {tid for tid, r in task_to_rec.items()
                    if (r.get("status") or "").lower() == "closed"}
    already_closed = {c["chat_id"] for c in (closed or [])}
    store = {tid: reaper._slim(res) for tid, res in results.items()}
    return reaper.classify(store, task_to_rec, chat_to_tasks, already_closed, closed_tasks)


def ready_chats(ready):
    return sorted({r["chat_id"] for r in ready})


def held_reasons(held):
    return {h["chat_id"]: h["reason"] for h in held}


# ---------------------------------------------------------------- (a) + (b)
# chat-X: A done + B 진행 중 → held(active-task:B). chat-Y: done 만 → ready.
disp = [
    {"task_id": "req-A", "chat_id": "chat-X", "verified": True},
    {"task_id": "req-B", "chat_id": "chat-X", "verified": True},
    {"task_id": "req-C", "chat_id": "chat-Y", "verified": True},
]
results = {
    "req-A": {"status": "done", "chat_id": "chat-X"},
    "req-C": {"status": "done", "chat_id": "chat-Y"},
}
ready, held = run(disp, results)
check("(b) done 만 → ready", ["chat-Y"], ready_chats(ready))
check("(a) done+진행중 → held", "active-task:req-B", held_reasons(held).get("chat-X"))
check("(a) chat-X 는 ready 에 없음", False, "chat-X" in ready_chats(ready))

# ---------------------------------------------------------------- (c) test 만
disp = [
    {"task_id": "test-1", "chat_id": "chat-T", "verified": True},
    {"task_id": "e2e-2", "chat_id": "chat-T", "verified": True},
]
results = {
    "test-1": {"status": "done", "chat_id": "chat-T"},
    "e2e-2": {"status": "done", "chat_id": "chat-T"},
}
ready, held = run(disp, results)
check("(c) test 접두만 → ready", ["chat-T"], ready_chats(ready))
check("(c) test 만 → held 없음", {}, held_reasons(held))

# ---------------------------------------------------------------- (d) closed 기록
disp = [{"task_id": "req-D", "chat_id": "chat-D", "verified": True}]
results = {"req-D": {"status": "done", "chat_id": "chat-D"}}
ready, held = run(disp, results, closed=[{"task_id": "req-D", "chat_id": "chat-D", "status": "closed"}])
check("(d) closed 기록 있음 → ready 아님", [], ready_chats(ready))

# ---------------------------------------------------------------- (e) test sibling 진행 중
# chat-E: req-done(done) + test-active(진행 중). test 는 색인에서 빠지므로 held 아님.
disp = [
    {"task_id": "req-done", "chat_id": "chat-E", "verified": True},
    {"task_id": "test-active", "chat_id": "chat-E", "verified": True},
]
results = {"req-done": {"status": "done", "chat_id": "chat-E"}}
ready, held = run(disp, results)
check("(e) test sibling 진행 중 → held 아님(ready)", ["chat-E"], ready_chats(ready))

# ---------------------------------------------------------------- (f) placeholder
disp = [{"task_id": "req-F", "chat_id": "(handled-in-console)", "verified": True}]
results = {"req-F": {"status": "done", "chat_id": "(handled-in-console)"}}
ready, held = run(disp, results)
check("(f) placeholder → ready 없음", [], ready_chats(ready))
check("(f) placeholder → held 없음", {}, held_reasons(held))

# ---------------------------------------------------------------- (g) 보호 채팅
disp = [{"task_id": "req-G", "chat_id": CONSOLE, "verified": True}]
results = {"req-G": {"status": "done", "chat_id": CONSOLE}}
ready, held = run(disp, results)
check("(g) 보호 채팅 → held(protected)", "protected", held_reasons(held).get(CONSOLE))

# ---------------------------------------------------------------- (h) needs_user
disp = [{"task_id": "req-H", "chat_id": "chat-H", "verified": True}]
results = {"req-H": {"status": "done", "needs_user": True, "chat_id": "chat-H"}}
ready, held = run(disp, results)
check("(h) needs_user → held", "needs_user", held_reasons(held).get("chat-H"))

# ---------------------------------------------------------------- (i) answered-* sibling
# chat-I: req-done(done) + req-ans(status=answered-in-chat) → 둘 다 종료 → ready.
disp = [
    {"task_id": "req-done", "chat_id": "chat-I", "verified": True},
    {"task_id": "req-ans", "chat_id": "chat-I", "verified": True, "status": "answered-in-chat"},
]
results = {"req-done": {"status": "done", "chat_id": "chat-I"}}
ready, held = run(disp, results)
check("(i) answered-* sibling 종료 → ready", ["chat-I"], ready_chats(ready))

# ---------------------------------------------------------------- (j) dispatched 매핑 우선
# 결과의 chat_id 가 콘솔이어도, dispatched 가 작업채팅(chat-J)이면 그쪽으로 판정 → ready.
disp = [{"task_id": "req-J", "chat_id": "chat-J", "verified": True}]
results = {"req-J": {"status": "done", "chat_id": CONSOLE}}
ready, held = run(disp, results)
check("(j) dispatched 매핑 우선 → chat-J ready", ["chat-J"], ready_chats(ready))

print("----")
print(f"pass={passed} fail={failed}")
if failed:
    print("CHAT_REAPER_FAILED")
    sys.exit(1)
print("CHAT_REAPER_OK")
