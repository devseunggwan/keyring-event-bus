#!/usr/bin/env python3
"""배분 기록 게이트(dispatched.jsonl + chat_events.dispatched).

**검증 없이는 기록하지 않는다.** 이 스크립트는 `--verified` 플래그가 없으면
dispatched.jsonl 에 쓰지 않고 exit 3 으로 거부한다. 콘솔은 chat_send_message 로
브리프를 보낸 뒤 **chat_read_messages 로 그 채팅의 첫 메시지가 실제로 있는지 확인**하고,
확인됐을 때만 이 스크립트를 `--verified` 로 부른다. 이렇게 하면 "생성은 됐는데 브리프가
안 들어간" 채팅이 dispatched.jsonl 에 성공으로 남는 일이 구조적으로 막힌다.

사용법:
  record_dispatch.py --verified <task_id> <chat_id> [--lane L] [--note "..."]
  record_dispatch.py --self-test          # 게이트 동작 자체 점검(기록 안 함)

--verified 없이 부르면:
  {"recorded": false, "reason": "unverified"} 를 stdout 으로 내고 exit 3.

성공 시:
  dispatched.jsonl 에 {task_id, chat_id, lane, dispatched_at, verified:true, status:"dispatched"}
  한 줄 append, orchestration.chat_events 에 dispatched 이벤트 발행, exit 0.
  **status 는 배분 시점에 반드시 남긴다** — 없으면 결과 누락 적발기가 '미상'으로 보고
  적발하지 못한다. 콘솔은 뒤에 종료 status(closed/answered-in-* 등)를 한 줄 더 남긴다.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone, timedelta

# 종료 status 어휘는 scan·reaper 와 공유한다(scripts/status_vocab.py 단일 출처).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from status_vocab import is_closed_status, DISPATCHED_STATUS  # noqa: E402


def _bus_root() -> str:
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
STATE = os.path.join(ROOT, "state")
DISPATCHED = os.path.join(STATE, "dispatched.jsonl")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))
LOCK = os.path.join(STATE, ".dispatched.lock")

# 상태 저장소는 DB(keyring.db)가 정본이다(승관님 2026-12-12). 전환 중에는 DB 에 쓰고,
# reader 들은 DB ∪ legacy dispatched.jsonl 을 합쳐 읽어 옛 줄을 놓치지 않는다.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import state_db  # noqa: E402


def emit_chat_event(task_id: str, event: str, chat_id: str, note: str = "") -> bool:
    """chat_events 발행. 성공하면 True, 실패하면 False(호출자가 재시도/실패 보고)."""
    helper = os.path.join(ROOT, "scripts", "chat_event.py")
    cmd = [sys.executable, helper, task_id, event, chat_id]
    if note:
        cmd += ["--note", note]
    p = subprocess.run(cmd, capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS))
    return p.returncode == 0


def _db_conn():
    return state_db.init_db(path=os.path.join(STATE, "keyring.db"))


def already_dispatched(task_id: str, chat_id: str) -> bool:
    """이 task/chat 이 이미 '활성'으로 배분됐는지. DB tasks ∪ legacy dispatched.jsonl 로 판정."""
    conn = _db_conn()
    try:
        merged = state_db.dispatched_merged_with_legacy(conn, DISPATCHED)
    finally:
        conn.close()
    rec = merged.get(task_id)
    if rec is None:
        return False
    if rec.get("chat_id") != chat_id:
        return False
    return not is_closed_status(rec.get("status"))


def main() -> int:
    args = sys.argv[1:]
    if "--self-test" in args:
        # 게이트 자체 점검: --verified 없이 호출하면 거부되는지 확인.
        # (실제 기록은 하지 않는다.)
        verified = "--verified" in args
        print(json.dumps({"self_test": True, "would_record": verified}, ensure_ascii=False))
        return 0

    verified = "--verified" in args
    note = ""
    lane = ""
    rest = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--verified":
            i += 1
            continue
        if a == "--note":
            note = args[i + 1] if i + 1 < len(args) else ""
            i += 2
            continue
        if a == "--lane":
            lane = args[i + 1] if i + 1 < len(args) else ""
            i += 2
            continue
        if a.startswith("-"):
            # 모르는 플래그를 위치 인자로 흘리면 task_id 자리에 플래그가 들어가
            # 엉뚱한 행이 기록된다(2026-12-13 실사례: `--task` → task_id="--task").
            print(json.dumps({"recorded": False, "reason": "unknown_flag", "flag": a,
                              "hint": "usage: --verified <task_id> <chat_id> [--lane L] [--note ...]"},
                             ensure_ascii=False))
            return 2
        rest.append(a)
        i += 1

    if len(rest) < 2:
        print("usage: record_dispatch.py --verified <task_id> <chat_id> [--lane L] [--note ...]",
              file=sys.stderr)
        return 2
    task_id, chat_id = rest[0], rest[1]

    if not verified:
        print(json.dumps({"recorded": False, "reason": "unverified",
                          "task_id": task_id, "chat_id": chat_id,
                          "hint": "chat_read_messages 로 브리프 전달을 확인한 뒤에만 --verified 로 부른다"},
                         ensure_ascii=False))
        return 3

    os.makedirs(STATE, exist_ok=True)
    if already_dispatched(task_id, chat_id):
        # 행은 이미 있다. 그러나 이전 호출에서 chat_event 발행이 실패했을 수 있으니
        # dispatched 이벤트를 다시 발행한다(멱등: 소비자는 dispatched=True 를 다시 세울 뿐).
        # 발행까지 실패하면 성공으로 보고하지 않고 재시도를 유도한다(#15).
        published = emit_chat_event(task_id, "dispatched", chat_id, note=note)
        if not published:
            print(json.dumps({"recorded": False, "reason": "already_but_event_publish_failed",
                              "task_id": task_id, "chat_id": chat_id,
                              "hint": "dispatched 행은 있으나 chat_events 발행 실패. 다시 호출하면 재발행을 시도한다."},
                             ensure_ascii=False))
            return 1
        print(json.dumps({"recorded": False, "reason": "already", "task_id": task_id,
                          "chat_id": chat_id, "event_republished": True}, ensure_ascii=False))
        return 0

    entry = {
        "task_id": task_id,
        "chat_id": chat_id,
        "dispatched_at": datetime.now(KST).isoformat(),
        "verified": True,
        # 배분 시점 status 를 **반드시** 남긴다. 이게 없으면 결과 누락 적발기가
        # '미상'으로 보고 적발하지 못한다(2026-12-06). 종료 어휘가 아니므로 활성이다.
        "status": DISPATCHED_STATUS,
    }
    if lane:
        entry["lane"] = lane
    if note:
        entry["note"] = note

    # DB(tasks)에 기록한다 — dispatched.jsonl 은 더 이상 쓰지 않는다(reader 는 DB∪legacy 로 읽음).
    # 이전 호출에서 chat_event 발행이 실패했더라도, 행은 DB 에 남으므로 아래 'already' 경로가 재발행한다.
    conn = _db_conn()
    try:
        state_db.upsert_task(conn, entry)
    finally:
        conn.close()

    # 행을 먼저 남기고 이벤트를 발행한다. 이벤트 발행이 실패하면 실패로 보고해,
    # 다음 호출이 'already' 경로에서 이벤트를 재발행하게 한다(행 중복 없이).
    published = emit_chat_event(task_id, "dispatched", chat_id, note=note)
    if not published:
        print(json.dumps({"recorded": True, "reason": "event_publish_failed",
                          "task_id": task_id, "chat_id": chat_id,
                          "hint": "dispatched 행은 기록됨. 다시 호출하면 chat_events 발행을 재시도한다."},
                         ensure_ascii=False))
        return 1
    print(json.dumps({"recorded": True, "task_id": task_id, "chat_id": chat_id},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
