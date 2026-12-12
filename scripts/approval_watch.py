#!/usr/bin/env python3
"""approval_watch.py — 디스코드 승인 강제 훅의 판정 엔진.

승관님 지시(2026-12-12): "무조건 디스코드 스레드로 답변하도록" / "하네스가 답이 없는 부분이라
훅으로 디스코드 답변을 강제하세요"

하는 일:
  1) `approvals` 테이블의 state='open' 을 본다.
  2) 디스코드 스레드 답이 착지했으면 → wake (콘솔이 실행하러 간다). state='answered' 로 넘긴다.
  3) 아직 답이 없으면 → silent. 대기 중이라는 이유로 깨우지 않는다(소음 금지).
  4) 승인 없이 지나간 흔적(게이트를 우회한 실행)은 잡지 않는다 — 게이트가 이미 막는다.

출력: HATCH_HOOK_RESULT:{...} 한 줄. decision=wake|silent.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(ROOT, "state", "keyring.db")
BRIDGE_STATE = os.path.join(ROOT, "state", "discord_bridge.json")


def emit(decision: str, reason: str, **extra) -> None:
    payload = {"decision": decision, "reason": reason, **extra}
    print("HATCH_HOOK_RESULT:" + json.dumps(payload, ensure_ascii=False))


def bridge_questions() -> dict:
    """브리지 질문 상태 — 정본은 DB `bridge_state`(name='bridge').

    `state/discord_bridge.json` 파일은 2026-12-12 DB 전환 뒤 갱신이 멈춘 낡은 사본이다.
    그것만 읽으면 디스코드 답이 착지해도 영영 silent 로 남는다(실제로 PR #36·#39·#41
    승인이 2026-12-12 11:5x 에 착지했는데 12시간 동안 실행되지 않았다).
    """
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
        row = c.execute("select json from bridge_state where name='bridge'").fetchone()
        c.close()
        if row and row[0]:
            d = json.loads(row[0])
            q = d.get("questions")
            if isinstance(q, dict) and q:
                return q
    except Exception:
        pass
    try:
        d = json.load(open(BRIDGE_STATE, errors="replace"))
        q = d.get("questions")
        return q if isinstance(q, dict) else {}
    except Exception:
        return {}


def main() -> int:
    if not os.path.exists(DB):
        emit("silent", "no db")
        return 0
    try:
        c = sqlite3.connect(DB, timeout=10)
        c.execute("""CREATE TABLE IF NOT EXISTS approvals(
            request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
            title TEXT, state TEXT NOT NULL, decision TEXT,
            created_at INTEGER, answered_at INTEGER)""")
        rows = c.execute("select request_id,kind,target,title,created_at from approvals "
                         "where state='open' order by created_at").fetchall()
    except Exception as e:
        emit("silent", f"db error: {e}")
        return 0

    if not rows:
        c.close()
        emit("silent", "no open approvals")
        return 0

    q = bridge_questions()
    answered = []
    now = int(time.time())
    for rid, kind, target, title, created in rows:
        meta = q.get(rid) or {}
        ans = (meta.get("decision") or "").strip()
        if meta.get("answered") and ans:
            c.execute("update approvals set state='answered', decision=?, answered_at=? "
                      "where request_id=?", (ans, now, rid))
            answered.append({"request_id": rid, "kind": kind, "target": target,
                             "title": title, "decision": ans})
    c.commit()
    c.close()

    if answered:
        emit("wake", f"디스코드 승인 답 {len(answered)}건 도착 — 이제 실행",
             approvals=answered,
             instruction=("승인된 항목을 실행하고, 결과를 같은 디스코드 스레드에 남긴다. "
                          "채팅으로 승인을 다시 묻지 않는다."))
        return 0

    emit("silent", f"open approvals {len(rows)}건 대기 중(답 없음)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
