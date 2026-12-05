#!/usr/bin/env python3
"""사이드 채팅 생애 이벤트를 orchestration.chat_events 에 발행한다.

사용법:
  chat_event.py <task_id> <event> <chat_id> [--note "..."]
    event ∈ created | dispatched | closed | abandoned

- created    : chat_create 직후. **빈 세션 감지의 기준점**이다(이 이벤트만 있고
               dispatched 가 일정 시간 안에 없으면 빈 세션 후보).
- dispatched : 브리프 전달이 확인된 뒤(record_dispatch.py 가 발행).
- closed     : 정상 정리(chat_delete) 시.
- abandoned  : 브리프 전달 실패로 채팅을 지운 경우(빈 세션 아님으로 표시).

원자성 메모: created 와 dispatched 는 서로 다른 시점이다. 그 사이에 콘솔이 죽으면
created 만 남고 dispatched 가 없어 empty_session_scan 이 잡아낸다. 그래서 created 는
반드시 chat_create **직후** 발행하고, dispatched 는 브리프 전달 확인 **뒤**에만 발행한다.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone, timedelta


def _bus_root() -> str:
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))
VALID = {"created", "dispatched", "closed", "abandoned"}


def produce(topic: str, payload: dict, key: str | None = None) -> int:
    cmd = ["rpk", "topic", "produce", topic, "-f", "%v"]
    if key:
        cmd[4:4] = ["-k", key]
    p = subprocess.run(cmd, input=json.dumps(payload, ensure_ascii=False).encode(),
                       env=dict(os.environ, RPK_BROKERS=BROKERS),
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return p.returncode


def main() -> int:
    args = [a for a in sys.argv[1:]]
    note = ""
    if "--note" in args:
        i = args.index("--note")
        note = args[i + 1] if i + 1 < len(args) else ""
        del args[i:i + 2]
    if len(args) < 3:
        print("usage: chat_event.py <task_id> <event> <chat_id> [--note ...]", file=sys.stderr)
        return 2
    task_id, event, chat_id = args[0], args[1], args[2]
    if event not in VALID:
        print(f"invalid event: {event} (allowed: {sorted(VALID)})", file=sys.stderr)
        return 2
    if not chat_id:
        print("chat_id required", file=sys.stderr)
        return 2
    payload = {
        "task_id": task_id,
        "event": event,
        "chat_id": chat_id,
        "ts": datetime.now(KST).isoformat(),
    }
    if note:
        payload["note"] = note
    rc = produce("orchestration.chat_events", payload, key=task_id)
    if rc != 0:
        print(f"produce failed rc={rc}", file=sys.stderr)
        return 1
    print(f"chat_event {event} {task_id} {chat_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
