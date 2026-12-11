#!/usr/bin/env python3
"""배분 훅(dispatch-watch)의 판정 엔진.

**결함 수정(2026-12-05)**: 이전 훅은 wake 를 발화하기 *전에* 오프셋 포인터를
high_watermark 로 전진시켰다. 그래서 콘솔이 알림을 받고 실제 배분(chat_create +
브리프 전달 + record-dispatch)을 마치기 전에 어떤 이유로든 처리되지 않으면 그
이벤트는 영구히 재알림되지 않았다. "알림"을 "처리 완료"로 취급한 구조였다.

**구조(읽기/처리/pending 분리)**:
- 읽기 위치(`orchestrator_dispatch.read.json`): 어디까지 읽었는가. **처리와 무관**하게
  읽은 만큼 전진한다. 그래서 offset 0 의 한 작업이 막혀도 offset 500 의 새 작업을
  계속 읽어 pending 에 넣는다(한 작업이 뒤 작업을 가리지 않는다).
- pending 집합(`orchestrator_dispatch.pending.json`): 아직 dispatched.jsonl 에 기록되지
  않은 queued 이벤트의 **내구성 있는 목록**. 매 폴 재알림 판정은 이 집합 위에서 한다.
  배분이 기록되면(dispatched.jsonl) 또는 테스트 접두이면 집합에서 뺀다.
- 처리 완료 포인터(`orchestrator_dispatch.processed.json`): 표시용. 각 파티션에서
  pending 중 가장 작은 offset(없으면 읽기 위치) = 그 아래는 모두 처리됨.

dispatched.jsonl 이 회전(.1)돼도 이미 배분된 task_id 를 계속 알아보도록 회전본도 읽는다.

재알림 관리: 정상 대기 중에는 REWAKE_SECS 간격으로만 다시 알리고, 최초 발견 후
FAILURE_GRACE_SECS 가 지나도 배분되지 않으면 `dispatch_failures` 로 '배분 실패'를
표시한 뒤 FAILURE_REWAKE_SECS 간격으로만 다시 알린다(무한 10초 재알림 방지 + 유실 방지).
진행 중(pending) 항목의 재알림 상태는 크기 상한으로 지우지 않는다(오래된 것만 정리).

출력(한 줄 JSON):
  {"decision":"wake","reason":"...","payload":{...}}  또는
  {"decision":"silent","reason":"..."}

KEYRING_HOOK_DRY_RUN=1 이면 상태 파일을 쓰지 않는다(훅 런타임 규칙과 동일).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path


def _bus_root() -> str:
    """Harness root: KEYRING_BUS_ROOT if set, else the checkout this file lives in."""
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
SCRIPTS = os.path.join(ROOT, "scripts")
STATE = os.path.join(ROOT, "state")
DISPATCHED = os.environ.get("DISPATCH_DISPATCHED_FILE") or os.path.join(STATE, "dispatched.jsonl")
CONSUME_NEW = os.path.join(SCRIPTS, "consume_new.py")

HOOK_STATE_DIR = os.environ.get("KEYRING_HOOK_STATE") or os.environ.get("HATCH_HOOK_STATE_DIR") \
    or os.path.expanduser("~/.config/keyring/hook-state")
READ = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.read.json")
PENDING = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.pending.json")
PROCESSED = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.processed.json")
FAILED = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.failed.json")
LEGACY = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.parts.json")

TOPIC = os.environ.get("DISPATCH_TOPIC", "orchestration.dispatch")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))

FAILURE_GRACE_SECS = int(os.environ.get("DISPATCH_FAILURE_GRACE_SECS", "300"))  # 유예: 정상 배분 진행 중으로 보는 시간(오탐 방지)
REWAKE_SECS = int(os.environ.get("DISPATCH_REWAKE_SECS", "120"))          # 대기 중 재알림 최소 간격(10초 폴 스팸 방지)
FAILURE_REWAKE_SECS = int(os.environ.get("DISPATCH_FAILURE_REWAKE_SECS", "900"))  # 실패 표시 뒤 재알림 간격
MAX_READ = 500
PENDING_MAX_AGE_SECS = int(os.environ.get("DISPATCH_PENDING_MAX_AGE_SECS", str(7 * 24 * 3600)))  # 오래된 pending 정리(안전 상한)

# 검증용 접두. `req-` 는 실제 디스코드 요청의 정식 접두라 여기에 넣지 않는다
# (`req-filter-` 같은 값도 하드코딩하지 않는다 — 검증용은 test-/e2e-/audit-/verify 접두를 쓴다).
TEST_PREFIX = ("e2e-", "test-", "test_", "audit-", "audit_", "verify", "smoke", "live-", "probe")


def is_test(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX)


def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _epoch(v, default=0.0) -> float:
    """숫자 epoch 또는 ISO 문자열을 epoch 초로. 실패 시 default."""
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and v:
        try:
            return float(v)
        except ValueError:
            try:
                return datetime.fromisoformat(v).timestamp()
            except Exception:
                return default
    return default


def partition_hw(topic: str) -> dict[str, int]:
    p = subprocess.run(["rpk", "topic", "describe", topic, "--format", "json"],
                       capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS))
    try:
        data = json.loads(p.stdout.decode() or "[]")
        return {str(x["partition"]): int(x["high_watermark"]) for x in data[0]["partitions"]}
    except Exception:
        return {}


def read_new(read: dict[str, int]) -> list[dict]:
    """consume_new.py 로 read..hw 구간을 읽는다(읽기 전용, 상태 갱신 없음)."""
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(read, f)
        p = subprocess.run([sys.executable, CONSUME_NEW, TOPIC, tmp, "--max", str(MAX_READ)],
                           capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS))
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass
    out = []
    for line in (p.stdout.decode() or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        val = rec.get("value")
        if isinstance(val, str):
            try:
                val = json.loads(val)
            except Exception:
                val = {}
        rec["value"] = val or {}
        out.append(rec)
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


def dispatched_ids() -> set[str]:
    """이미 배분된 task_id 집합. 정본은 keyring.db(tasks), 전환 중에는 legacy
    dispatched.jsonl(+회전본)도 합친다. 테스트가 DISPATCH_DISPATCHED_FILE 로 파일을
    명시하면 그 파일만 읽는다."""
    import state_db
    if os.environ.get("DISPATCH_DISPATCHED_FILE"):
        ids = set()
        for path in (DISPATCHED + ".1", DISPATCHED):
            for line in _iter_lines(path):
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                tid = r.get("task_id")
                if tid:
                    ids.add(tid)
        return ids
    conn = state_db.init_db(path=os.path.join(STATE, "keyring.db"))
    try:
        return state_db.dispatched_ids(conn) | {r.get("task_id")
                                                for r in state_db.legacy_jsonl(DISPATCHED)
                                                if r.get("task_id")}
    finally:
        conn.close()


def main() -> int:
    dry = os.environ.get("KEYRING_HOOK_DRY_RUN") == "1" or os.environ.get("HATCH_HOOK_DRY_RUN") == "1"
    os.makedirs(HOOK_STATE_DIR, exist_ok=True)

    hw = partition_hw(TOPIC)
    if not hw:
        print(json.dumps({"decision": "silent", "reason": "redpanda unreachable"}, ensure_ascii=False))
        return 0

    # 읽기 위치. 최초 실행: processed 가 있으면 거기서부터(이미 읽은 구간 재읽기 방지),
    # 없으면 0 부터. 이미 배분된 건 dispatched.jsonl(.1) 로 걸러지므로 안전하다.
    if os.path.exists(READ):
        read = {str(k): int(v) for k, v in load_json(READ, {}).items()}
    elif os.path.exists(PROCESSED):
        read = {str(k): int(v) for k, v in load_json(PROCESSED, {}).items()}
    else:
        read = {}
    read_previous = dict(read)

    events = read_new(read)
    done = dispatched_ids()

    # pending 집합을 로드(내구성). key = "part:offset".
    raw_pending = load_json(PENDING, [])
    pending: dict[str, dict] = {}
    if isinstance(raw_pending, list):
        for e in raw_pending:
            if isinstance(e, dict) and e.get("partition") is not None and e.get("offset") is not None:
                pending[f"{e['partition']}:{e['offset']}"] = e

    now = time.time()
    now_iso = datetime.now(KST).isoformat()

    # 1) 새로 읽은 이벤트를 읽기 위치에 반영하고 pending 에 반영한다.
    for ev in events:
        part = str(ev.get("partition"))
        offset = int(ev.get("offset", 0))
        # 읽은 만큼 읽기 위치 전진(처리와 무관). 여러 개면 최대값으로.
        read[part] = max(read.get(part, 0), offset + 1)
        key = f"{part}:{offset}"
        val = ev.get("value") or {}
        tid = val.get("task_id") or ""
        # 이미 배분됐거나 테스트 레코드 → pending 에 넣지 않는다.
        if tid and (tid in done or is_test(tid)):
            pending.pop(key, None)
            continue
        # queued 만 배분 대상(닫힘 등은 제외).
        if val.get("state") != "queued":
            pending.pop(key, None)
            continue
        if key not in pending:
            pending[key] = {
                "partition": ev.get("partition"),
                "offset": ev.get("offset"),
                "value": val,
                "first_seen": now,
                "first_seen_iso": now_iso,
                "count": 0,
                "last_wake": 0,
                "last_failure_wake": 0,
                "flagged": False,
            }

    # 2) pending 에서 '이미 배분됨/테스트' 로 바뀐 항목을 뺀다(폴 사이에 배분된 것).
    for key in list(pending):
        tid = (pending[key].get("value") or {}).get("task_id") or ""
        if tid and (tid in done or is_test(tid)):
            pending.pop(key, None)

    # 3) 처리 완료 포인터(표시용): 각 파티션에서 pending 중 최소 offset, 없으면 읽기 위치.
    min_pending: dict[str, int] = {}
    for e in pending.values():
        part = str(e.get("partition"))
        off = int(e.get("offset", 0))
        if part not in min_pending or off < min_pending[part]:
            min_pending[part] = off
    processed: dict[str, int] = {}
    for part in set(list(read.keys()) + list(min_pending.keys())):
        if part in min_pending:
            processed[part] = min_pending[part]
        else:
            processed[part] = read.get(part, 0)

    # 4) 재알림 관리(진행 중 pending 위에서).
    retry_info, failures = {}, []
    pending_now: list[dict] = []
    for key, e in pending.items():
        tid = (e.get("value") or {}).get("task_id") or ""
        first_seen = _epoch(e.get("first_seen"), now)
        e["first_seen"] = first_seen
        e.setdefault("first_seen_iso", now_iso)
        age = now - first_seen
        if age >= FAILURE_GRACE_SECS:
            e["flagged"] = True
            failures.append({"task_id": tid, "wake_count": int(e.get("count", 0)),
                             "first_seen": e.get("first_seen_iso"), "age_secs": int(age)})
            if now - _epoch(e.get("last_failure_wake"), 0) < FAILURE_REWAKE_SECS:
                continue  # 실패 재알림 간격 전 → 이번 폴 조용히 넘김
            e["last_failure_wake"] = now
        else:
            if now - _epoch(e.get("last_wake"), 0) < REWAKE_SECS:
                continue  # 정상 대기: 최근에 알렸으면 이번 폴은 건너뛴다(10초 스팸 방지).
        e["count"] = int(e.get("count", 0)) + 1
        e["last_wake"] = now
        retry_info[tid] = e["count"]
        pending_now.append({"partition": e.get("partition"), "offset": e.get("offset"),
                            "value": e.get("value")})

    # 5) 오래된 pending 정리(안전 상한). 진행 중 항목을 크기로 지우지 않는다 —
    #    PENDING_MAX_AGE_SECS 를 넘긴 것만 정리한다. 단 **미해결 작업을 조용히 버리지 않는다**:
    #    READ 가 이미 그 이벤트를 지나쳤으므로 pending 에서 지우면 영영 사라진다. 그래서
    #    durable 실패 큐(FAILED)로 옮겨 남기고, 그 폴에 실패 알림을 낸다(#7).
    failed_prev = load_json(FAILED, [])
    if not isinstance(failed_prev, list):
        failed_prev = []
    failed_keys = {f"{f.get('partition')}:{f.get('offset')}" for f in failed_prev if isinstance(f, dict)}
    expired_now: list[dict] = []
    for key in list(pending):
        first_seen = _epoch(pending[key].get("first_seen"), now)
        if now - first_seen > PENDING_MAX_AGE_SECS:
            e = pending.pop(key)
            tid = (e.get("value") or {}).get("task_id") or ""
            rec = {"task_id": tid, "partition": e.get("partition"), "offset": e.get("offset"),
                   "value": e.get("value"), "first_seen": e.get("first_seen_iso"),
                   "expired_at": now_iso, "wake_count": int(e.get("count", 0))}
            if key not in failed_keys:
                failed_prev.append(rec)
                failed_keys.add(key)
            expired_now.append(rec)
            # 만료된 미해결 작업도 이번 폴 알림 대상에 포함(아래에서 억제되지 않게).
            failures.append({"task_id": tid, "wake_count": int(e.get("count", 0)),
                             "first_seen": e.get("first_seen_iso"),
                             "age_secs": int(now - first_seen), "expired": True})
            pending_now.append({"partition": e.get("partition"), "offset": e.get("offset"),
                                "value": e.get("value"), "expired": True})

    if not dry:
        # PENDING 을 READ 보다 **먼저** 저장한다(#7/#6). 순서가 반대면, 사이에 죽었을 때
        # READ 는 새 이벤트를 지나쳤는데 PENDING 은 옛 것이라 그 이벤트가 영영 유실된다.
        # 반대 순서면 최악이 재생이고, partition:offset 키가 중복 pending 을 막는다.
        save_json(PENDING, list(pending.values()))
        save_json(READ, read)
        save_json(PROCESSED, processed)
        if expired_now:
            save_json(FAILED, failed_prev)

    if not pending and not expired_now:
        print(json.dumps({"decision": "silent", "reason": "all already dispatched",
                          "payload": {"high_watermark": hw, "previous": read_previous}},
                         ensure_ascii=False))
        return 0

    if not pending_now:
        print(json.dumps({"decision": "silent",
                          "reason": "pending dispatches within re-alert interval",
                          "payload": {"dispatch_failures": failures}}, ensure_ascii=False))
        return 0

    if failures:
        reason = f"배분 실패 {len(failures)}건 (재알림 상한 초과) + 대기 {len(pending_now)}건"
    else:
        reason = f"배분할 새 작업 {len(pending_now)}건 (dispatch 토픽)"

    payload = {
        "high_watermark": hw,
        "previous": read_previous,
        "processed": processed,
        "dispatch_events": pending_now,
        "retry": retry_info,
        "dispatch_failures": failures,
    }
    print(json.dumps({"decision": "wake", "reason": reason, "payload": payload},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
