#!/usr/bin/env python3
"""사이드 채팅 자동 정리 판정기(chat_reaper).

결과가 발행된 작업의 사이드 채팅 중 **지워도 되는 것**을 자동으로 골라 목록화한다.
- 삭제 도구(chat_delete/chat_archive)는 콘솔 에이전트만 갖는다. 이 스크립트는
  "무엇을 지워도 되는지"만 순수 로직으로 판정해 state/chat_reap_ready.json 에 쓴다.
  콘솔은 이 목록을 그대로 실행(chat_delete)하고 state/chat_closed.jsonl 에 기록하면 된다.

판정 규칙(안전 우선):
  · status == "done" 인 결과만 정리 후보.  failed / needs_user / 그 밖의 status 는 보류.
  · needs_user:true 필드가 있으면 보류(사용자 답 대기).
  · chat_id 가 없거나 placeholder(e2e-no-chat 등)면 지울 채팅이 없으니 제외.
  · 보호 채팅(고정 콘솔, Main chat)은 절대 제외.
  · 이미 chat_closed.jsonl 에 있거나 dispatched.jsonl 에 status=closed 로 기록됐으면 제외.
  · E2E/test 접두 task 는 실제 작업이 아니므로 정리 대상에 **포함**(먼저 치운다).

입력: orchestration.results(오프셋 포인터), state/dispatched.jsonl(chat_id 매핑)
출력: state/chat_reap_ready.json  {generated_at, ready:[{task_id,chat_id,status,reason}], held:[...]}
      state/chat_reap_ready.jsonl (신규 후보 append 로그)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path


def _bus_root() -> str:
    """Harness root: KEYRING_BUS_ROOT if set, else the checkout this file lives in."""
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
STATE = os.path.join(ROOT, "state")
OFFS = os.path.join(STATE, "reaper.result_offsets.json")
DISPATCHED = os.path.join(STATE, "dispatched.jsonl")
CLOSED = os.path.join(STATE, "chat_closed.jsonl")
READY = os.path.join(STATE, "chat_reap_ready.json")
READY_LOG = os.path.join(STATE, "chat_reap_ready.jsonl")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))

# 절대 지우면 안 되는 채팅
PROTECTED_CHATS = {
    "fcef37cf-8f8e-4e88-94a4-775c702ce141",  # 오케스트레이터 콘솔 (고정)
}
# placeholder / 지울 채팅이 없는 값(콘솔이 직접 처리했다고 적은 표기도 포함)
NO_CHAT = {"", "e2e-no-chat", "none", "null", "0", "(handled-in-console)", "handled-in-console"}
TEST_PREFIX = ("e2e-", "test-", "test_", "audit-", "audit_", "verify", "smoke", "live-", "probe")


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def consume_new(offsets: dict) -> list[dict]:
    helper = os.path.join(ROOT, "scripts", "consume_new.py")
    p = subprocess.run([helper, "orchestration.results", OFFS, "--max", "200"],
                       capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS))
    out = []
    for line in (p.stdout.decode() or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            val = rec.get("value")
            rec["parsed"] = json.loads(val) if isinstance(val, str) else (val or {})
            out.append(rec)
        except Exception:
            continue
    return out


def is_test(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX)


def build_dispatch_map() -> tuple[dict, set]:
    """dispatched.jsonl → (task_id→chat_id, closed task_id 집합)."""
    m, closed = {}, set()
    try:
        with open(DISPATCHED) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                tid = r.get("task_id")
                if not tid:
                    continue
                if r.get("status") == "closed":
                    closed.add(tid)
                if r.get("chat_id"):
                    m[tid] = r["chat_id"]
    except FileNotFoundError:
        pass
    return m, closed


def closed_chats() -> set:
    s = set()
    try:
        with open(CLOSED) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    s.add(json.loads(line).get("chat_id"))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    return s


def main() -> int:
    os.makedirs(STATE, exist_ok=True)
    offs = load_json(OFFS, {})
    disp_map, closed_tasks = build_dispatch_map()
    already_closed_chats = closed_chats()

    # 새 결과를 따라가며 task_id → 최신 결과를 모은다(같은 task 재발행 시 최신 우선).
    results: dict[str, dict] = {}
    for rec in consume_new(offs):
        part = str(rec.get("partition"))
        nxt = int(rec.get("offset", 0)) + 1
        res = rec.get("parsed") or {}
        tid = res.get("task_id") or ""
        if tid:
            results[tid] = res
        offs[part] = nxt
        save_json(OFFS, offs)

    ready, held = [], []
    for tid, res in results.items():
        status = (res.get("status") or "").strip()
        needs_user = res.get("needs_user") is True
        chat_id = res.get("chat_id") or disp_map.get(tid) or ""

        # 보류 사유 판정
        if needs_user:
            held.append({"task_id": tid, "chat_id": chat_id, "status": status, "reason": "needs_user"})
            continue
        if status != "done":
            held.append({"task_id": tid, "chat_id": chat_id, "status": status, "reason": f"status={status or 'none'}"})
            continue
        if str(chat_id) in NO_CHAT or not chat_id:
            # 지울 채팅이 없다(테스트/플레이스홀더 포함). 정리할 것 없음.
            continue
        if chat_id in PROTECTED_CHATS:
            held.append({"task_id": tid, "chat_id": chat_id, "status": status, "reason": "protected"})
            continue
        if tid in closed_tasks or chat_id in already_closed_chats:
            continue  # 이미 정리됨
        ready.append({"task_id": tid, "chat_id": chat_id, "status": status,
                      "reason": "done" + (" (test)" if is_test(tid) else "")})

    # 신규 후보만 로그에 남긴다(반복 기록 방지)
    # 안전 규칙: 같은 chat_id 가 ready 와 held 에 동시에 나오면 그 채팅은 held 로 강등한다
    # (한 task 라도 사용자 답 대기/실패면 그 채팅은 아직 지우면 안 된다).
    held_chats = {h["chat_id"] for h in held if h.get("chat_id")}
    ready = [r for r in ready if r["chat_id"] not in held_chats]

    prev_ids = set()
    try:
        with open(READY_LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    prev_ids.add(json.loads(line).get("chat_id"))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    with open(READY_LOG, "a") as f:
        for r in ready:
            if r["chat_id"] not in prev_ids:
                f.write(json.dumps({**r, "ts": datetime.now(KST).isoformat()}, ensure_ascii=False) + "\n")

    out = {"generated_at": datetime.now(KST).isoformat(), "ready": ready, "held": held}
    save_json(READY, out)
    print(f"reaper: ready={len(ready)} held={len(held)}", flush=True)
    for r in ready:
        print(f"  READY {r['task_id']} chat={r['chat_id']} {r['reason']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
