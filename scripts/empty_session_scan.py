#!/usr/bin/env python3
"""빈 세션(브리프가 안 들어간 사이드 채팅) 감지기.

orchestration.chat_events 토픽을 오프셋 포인터로 따라가며 채팅 생애를 재구성하고,
**created 만 있고 dispatched 가 유예시간(기본 180초) 안에 오지 않은 채팅**을 빈 세션 후보로
낸다. closed/abandoned 가 있으면 후보에서 뺀다(정상 종료·정리 완료).

또한 dispatched.jsonl 과 교차검증한다: dispatched.jsonl 에 (task,chat) 이 있는데
chat_events 에 dispatched 가 없으면 "구 기록(버스 이전)"이라 후보에서 제외한다
(과거 정상 배분을 빈 세션으로 오탐하지 않기 위함).

동시성·원자성(2026-12-05 리뷰 반영):
- main() 전체를 배타적 flock 으로 감싼다. 스냅샷(console_snapshot.sh)과 이 훅이 동시에
  이 스크립트를 돌려도, 한 실행이 다른 실행의 생애 갱신을 낡은 맵으로 덮어쓰지 않는다.
- **생애 상태를 오프셋보다 먼저 저장한다.** 오프셋만 전진하고 생애가 유실되면 그 채팅은
  영원히 감지되지 않는다. 순서를 life → offsets 로 둬서, 중간에 죽어도 다음 실행이
  같은 이벤트를 다시 처리한다(멱등).

출력: state/empty_sessions.json
  {generated_at, empty:[{task_id, chat_id, age_secs, reason}], counts:{...}}
  state/empty_sessions.jsonl (신규 후보 append 로그, 중복 방지)

종료코드 0 고정(훅이 매 폴 호출). 후보가 있으면 stdout 에 "EMPTY n" 을 낸다.
"""
from __future__ import annotations

import fcntl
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
STATE = os.path.join(ROOT, "state")
OFFS = os.path.join(STATE, "chat_events.offsets.json")
LIFE = os.path.join(STATE, "chat_lifecycle.json")
OUT = os.path.join(STATE, "empty_sessions.json")
OUT_LOG = os.path.join(STATE, "empty_sessions.jsonl")
DISPATCHED = os.path.join(STATE, "dispatched.jsonl")
LOCK = os.path.join(STATE, "empty_session_scan.lock")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))

GRACE_SECS = int(os.environ.get("EMPTY_SESSION_GRACE_SECS", "180"))
# 검증용 접두. `req-` 는 실제 디스코드 요청의 정식 접두라 여기에 넣지 않는다.
TEST_PREFIX = ("e2e-", "test-", "test_", "audit-", "audit_", "verify", "smoke", "live-", "probe")


def is_test(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX)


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


def parse_ts(s: str):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def consume_new(offs: dict) -> list[dict]:
    helper = os.path.join(ROOT, "scripts", "consume_new.py")
    p = subprocess.run([helper, "orchestration.chat_events", OFFS, "--max", "500"],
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


def _iter_lines(path: str):
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    yield line
    except FileNotFoundError:
        return


def dispatched_pairs() -> set:
    """dispatched 정본에서 (task_id, chat_id) 쌍. 정본은 keyring.db(tasks),
    전환 중에는 legacy dispatched.jsonl 도 합친다."""
    import state_db
    s = set()
    conn = state_db.init_db(path=os.path.join(STATE, "keyring.db"))
    try:
        merged = state_db.dispatched_merged_with_legacy(conn, DISPATCHED)
    finally:
        conn.close()
    for tid, r in merged.items():
        if r.get("chat_id"):
            s.add((tid, r.get("chat_id")))
    return s


def _run_locked() -> int:
    """flock 을 잡은 상태에서 실행되는 본체."""
    os.makedirs(STATE, exist_ok=True)
    offs = load_json(OFFS, {})
    life = load_json(LIFE, {})  # chat_id -> {task_id, created_ts, dispatched, closed, abandoned}

    changed_life = False
    for rec in consume_new(offs):
        part = str(rec.get("partition"))
        nxt = int(rec.get("offset", 0)) + 1
        ev = rec.get("parsed") or {}
        chat_id = ev.get("chat_id")
        event = ev.get("event")
        if chat_id and event:
            ent = life.get(chat_id) or {}
            ent["task_id"] = ev.get("task_id") or ent.get("task_id")
            if event == "created":
                ent["created_ts"] = ev.get("ts")
                ent["dispatched"] = ent.get("dispatched", False)
            elif event == "dispatched":
                ent["dispatched"] = True
                ent["dispatched_ts"] = ev.get("ts")
            elif event == "closed":
                ent["closed"] = True
            elif event == "abandoned":
                ent["abandoned"] = True
            life[chat_id] = ent
            changed_life = True
        offs[part] = nxt

    # **순서 중요**: 생애 상태를 먼저 저장하고, 그다음 오프셋을 저장한다.
    # 중간에 죽어도 오프셋이 앞서지 않으므로 다음 실행이 같은 이벤트를 다시 처리한다(멱등).
    if changed_life:
        save_json(LIFE, life)
    save_json(OFFS, offs)

    now = datetime.now(KST)
    known_pairs = dispatched_pairs()
    empty = []
    counts = {"created": 0, "dispatched": 0, "closed": 0, "abandoned": 0}
    for chat_id, ent in life.items():
        counts["created"] += 1
        # E2E/test 접두 작업은 빈 세션 후보에서 제외(실제 배분이 아니다).
        if is_test(ent.get("task_id") or ""):
            continue
        if ent.get("dispatched"):
            counts["dispatched"] += 1
            continue
        if ent.get("closed"):
            counts["closed"] += 1
            continue
        if ent.get("abandoned"):
            counts["abandoned"] += 1
            continue
        # 구 기록(dispatched.jsonl 엔 있는데 버스엔 없는)은 정상으로 본다.
        if (ent.get("task_id"), chat_id) in known_pairs:
            continue
        created = parse_ts(ent.get("created_ts") or "")
        if not created:
            continue
        age = (now - created).total_seconds()
        if age < GRACE_SECS:
            continue
        empty.append({"task_id": ent.get("task_id"), "chat_id": chat_id,
                      "age_secs": int(age), "reason": "created without dispatched"})

    # 스냅샷을 **먼저** 저장한다(#0). 로그 줄은 자기 후보가 스냅샷에 들어간 뒤에만 남는다.
    # 순서가 반대면, save 실패 시 훅이 이전 스냅샷으로 새 줄을 걸러 후보를 영영 놓친다.
    out = {"generated_at": now.isoformat(), "grace_secs": GRACE_SECS,
           "empty": empty, "counts": counts}
    save_json(OUT, out)

    # 신규 후보만 로그에 남긴다(락 안이라 prev 읽기→append 가 원자적).
    prev = set()
    for line in _iter_lines(OUT_LOG):
        try:
            prev.add(json.loads(line).get("chat_id"))
        except Exception:
            pass
    with open(OUT_LOG, "a") as f:
        for e in empty:
            if e["chat_id"] not in prev:
                f.write(json.dumps({**e, "ts": now.isoformat()}, ensure_ascii=False) + "\n")

    if empty:
        print(f"EMPTY {len(empty)}")
        for e in empty:
            print(f"  EMPTY {e['task_id']} chat={e['chat_id']} age={e['age_secs']}s")
    else:
        print(f"empty_sessions: none (created={counts['created']} dispatched={counts['dispatched']})")
    return 0


def main() -> int:
    os.makedirs(STATE, exist_ok=True)
    # 스냅샷과 훅이 동시에 돌아도 한 번에 하나만: 낡은 맵으로 덮어쓰는 유실을 막는다.
    with open(LOCK, "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            return _run_locked()
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


if __name__ == "__main__":
    sys.exit(main())
