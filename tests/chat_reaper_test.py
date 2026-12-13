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
import subprocess
import sys
import tempfile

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

# ================================================================
# 통합 테스트: 실제 main() 을 파일 모드로 돌려 영속 store·재실행·pruning·마이그레이션·
# 최종 held veto 를 검증한다(CodeRabbit nitpick 반영). 임시 state 디렉터리에서 실행.
# ================================================================

SCRIPT = os.path.join(ROOT, "scripts", "chat_reaper.py")


def run_main(tmp, dispatched, results, closed=None, extra_env=None):
    """main() 을 파일 모드로 한 번 실행한다. (ready, held, stdout) 반환."""
    st = os.path.join(tmp, "state")
    os.makedirs(st, exist_ok=True)
    disp_p = os.path.join(tmp, "dispatched.jsonl")
    closed_p = os.path.join(tmp, "chat_closed.jsonl")
    results_p = os.path.join(tmp, "results.jsonl")
    with open(disp_p, "w") as f:
        for r in dispatched:
            f.write(json.dumps(r) + "\n")
    with open(closed_p, "w") as f:
        for r in (closed or []):
            f.write(json.dumps(r) + "\n")
    with open(results_p, "w") as f:
        for tid, res in results.items():
            f.write(json.dumps({"value": {"task_id": tid, **res}}) + "\n")
    env = dict(os.environ)
    env.update({
        "KEYRING_BUS_ROOT": ROOT,
        "CHAT_REAPER_STATE_DIR": st,
        "CHAT_REAPER_DISPATCHED_FILE": disp_p,
        "CHAT_REAPER_CHAT_CLOSED_FILE": closed_p,
        "CHAT_REAPER_RESULTS_FILE": results_p,
    })
    env.update(extra_env or {})
    p = subprocess.run([sys.executable, SCRIPT], capture_output=True, env=env, text=True)
    ready_p = os.path.join(st, "chat_reap_ready.json")
    out = {}
    if os.path.exists(ready_p):
        out = json.load(open(ready_p))
    return out.get("ready", []), out.get("held", []), p.stdout + p.stderr


def _chats(lst):
    return sorted({x["chat_id"] for x in lst})


# 통합 (k): 반복 실행 — 1회차 B 진행중→held, 2회차 B 종료(answered)→ready.
with tempfile.TemporaryDirectory() as tmp:
    disp = [
        {"task_id": "req-A", "chat_id": "chat-K", "verified": True},
        {"task_id": "req-B", "chat_id": "chat-K", "verified": True},
    ]
    # 1회차: A done, B 활성.
    ready1, held1, _ = run_main(tmp, disp, {"req-A": {"status": "done", "chat_id": "chat-K"}})
    check("(k-1) 1회차 B 진행중 → held", "active-task:req-B",
          {h["chat_id"]: h["reason"] for h in held1}.get("chat-K"))
    # 2회차: B 가 answered-in-chat 로 종료(dispatched 레코드 추가) → A 의 채팅 ready.
    disp2 = disp + [{"task_id": "req-B", "chat_id": "chat-K", "verified": True,
                     "status": "answered-in-chat"}]
    ready2, held2, out2 = run_main(tmp, disp2, {"req-A": {"status": "done", "chat_id": "chat-K"}})
    check("(k-2) 2회차 B 종료 → chat-K ready", ["chat-K"], _chats(ready2))
    check("(k-2) 2회차 chat-K held 아님", None,
          {h["chat_id"]: h["reason"] for h in held2}.get("chat-K"))

# 통합 (l): 최종 held veto — 같은 chat 이 ready 후보와 held 사유를 동시에 가지면 held.
#   chat-L: req-done(done) + req-fail(status=failed 결과) → held(failed), ready 아님.
with tempfile.TemporaryDirectory() as tmp:
    disp = [
        {"task_id": "req-done", "chat_id": "chat-L", "verified": True},
        {"task_id": "req-fail", "chat_id": "chat-L", "verified": True},
    ]
    res = {
        "req-done": {"status": "done", "chat_id": "chat-L"},
        "req-fail": {"status": "failed", "chat_id": "chat-L"},
    }
    ready, held, _ = run_main(tmp, disp, res)
    check("(l) 최종 veto: failed sibling 있으면 ready 아님", [], _chats(ready))
    check("(l) 최종 veto: chat-L held", "status=failed",
          {h["chat_id"]: h["reason"] for h in held}.get("chat-L"))

# 통합 (m): 마이그레이션 — SEEN 이 없으면(첫 실행) 결과 파일을 0부터 읽어 store 를 채운다.
#   이전 결과가 store 에 없어 활성으로 오판되면 안 된다(여기선 results 파일이 결과 우주).
with tempfile.TemporaryDirectory() as tmp:
    disp = [{"task_id": "req-M", "chat_id": "chat-M", "verified": True}]
    ready, held, _ = run_main(tmp, disp, {"req-M": {"status": "done", "chat_id": "chat-M"}})
    check("(m) 첫 실행에서 결과 인식 → chat-M ready", ["chat-M"], _chats(ready))

# 통합 (n): test 접두 task 가 실패해도 다른 채팅을 held 로 만들지 않는다.
with tempfile.TemporaryDirectory() as tmp:
    disp = [
        {"task_id": "req-N", "chat_id": "chat-N", "verified": True},
        {"task_id": "test-fail", "chat_id": "chat-N", "verified": True},
    ]
    res = {
        "req-N": {"status": "done", "chat_id": "chat-N"},
        "test-fail": {"status": "failed", "chat_id": "chat-N"},
    }
    ready, held, _ = run_main(tmp, disp, res)
    check("(n) test 접두 실패 → chat-N ready(held 아님)", ["chat-N"], _chats(ready))

# 통합 (o): pruning — closed 채팅 결과는 store 에서 빠지되 열린 채팅 결과는 남는다.
with tempfile.TemporaryDirectory() as tmp:
    disp = [
        {"task_id": "req-closed", "chat_id": "chat-O-closed", "verified": True},
        {"task_id": "req-open", "chat_id": "chat-O-open", "verified": True},
    ]
    res = {
        "req-closed": {"status": "done", "chat_id": "chat-O-closed"},
        "req-open": {"status": "done", "chat_id": "chat-O-open"},
    }
    closed = [{"task_id": "req-closed", "chat_id": "chat-O-closed", "status": "closed"}]
    run_main(tmp, disp, res, closed=closed)
    seen = json.load(open(os.path.join(tmp, "state", "reaper.results_seen.json")))
    keys = set(seen.get("results", {}).keys())
    check("(o) pruning: closed 채팅 결과 제거", False, "req-closed" in keys)
    check("(o) pruning: 열린 채팅 결과 보존", True, "req-open" in keys)

# (p) 최근 배분된 채팅은 done 이어도 정리하지 않는다(2026-12-13 실사례)
from datetime import datetime as _dt, timedelta as _td
_now = _dt.now(reaper.KST)
_res = {"t1": {"status": "done", "needs_user": False, "chat_id": "chat-P"}}
_recs = {"t1": {"task_id": "t1", "chat_id": "chat-P",
                "dispatched_at": (_now - _td(hours=3)).isoformat()},
         "t2": {"task_id": "t2", "chat_id": "chat-P",
                "dispatched_at": (_now - _td(minutes=5)).isoformat()}}
_r, _h = reaper.classify(_res, _recs, {"chat-P": ["t1", "t2"]}, set(), set(),
                     recent_window_secs=7200)
_ok = not _r and any(x["reason"].startswith("recent-dispatch:") or
                     x["reason"].startswith("active-task:") for x in _h)
check("(p) 최근 배분 → 정리 보류", True, _ok)

# (q) reopened 기록은 closed 로 읽지 않는다
import tempfile as _tf, os as _os, subprocess as _sp
_d = _tf.mkdtemp()
_cl = _os.path.join(_d, "chat_closed.jsonl")
with open(_cl, "w") as _f:
    _f.write(json.dumps({"chat_id": "chat-R", "status": "reopened"}) + "\n")
    _f.write(json.dumps({"chat_id": "chat-C", "status": "closed"}) + "\n")
_code = (
    "import sys, os; sys.path.insert(0, 'scripts');"
    "import chat_reaper as r;"
    "c = r.closed_chats();"
    "print('OK' if ('chat-R' not in c and 'chat-C' in c) else 'BAD:'+str(c))"
)
_env = dict(_os.environ, CHAT_REAPER_CHAT_CLOSED_FILE=_cl,
            CHAT_REAPER_STATE_DIR=_d)
_q = _sp.run([sys.executable, "-c", _code], capture_output=True, text=True,
             cwd=_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
             env=_env)
_ok2 = "OK" in (_q.stdout or "")
check("(q) reopened 는 closed 아님", True, _ok2)

print("----")
print(f"pass={passed} fail={failed}")
if failed:
    print("CHAT_REAPER_FAILED")
    sys.exit(1)
print("CHAT_REAPER_OK")
