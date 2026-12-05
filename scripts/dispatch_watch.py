#!/usr/bin/env python3
"""배분 훅(dispatch-watch)의 판정 엔진.

**결함 수정(2026-12-05)**: 이전 훅은 wake 를 발화하기 *전에* 오프셋 포인터를
high_watermark 로 전진시켰다. 그래서 콘솔이 알림을 받고 실제 배분(chat_create +
브리프 전달 + record-dispatch)을 마치기 전에 어떤 이유로든 처리되지 않으면 그
이벤트는 영구히 재알림되지 않았다. "알림"을 "처리 완료"로 취급한 구조였다.

이 엔진은 **읽은 위치와 처리 완료 위치를 분리**한다.

- 처리 완료 위치(`orchestrator_dispatch.processed.json`, 파티션별 next offset):
  그 오프셋까지의 모든 이벤트가 실제로 배분됐다(dispatched.jsonl 에 task_id 가
  있다) 또는 테스트 레코드라 건너뛰었다고 확인된 **연속 지점**까지만 전진한다.
- 그래서 미배분 이벤트는 매 폴마다 다시 읽혀 다시 wake 된다(유실 없음).
  idempotency 는 dispatched.jsonl 로 유지된다(이미 배분된 건 다시 안 알림).

재알림 관리: 정상 대기 중에는 REWAKE_SECS 간격으로만 다시 알리고, 최초 발견 후
FAILURE_GRACE_SECS 가 지나도 배분되지 않으면 `dispatch_failures` 로 '배분 실패'를
표시한 뒤 FAILURE_REWAKE_SECS 간격으로만 다시 알린다(무한 10초 재알림 방지 + 유실 방지).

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
PROCESSED = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.processed.json")
LEGACY = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.parts.json")
RETRIES = os.path.join(HOOK_STATE_DIR, "orchestrator_dispatch.retries.json")

TOPIC = os.environ.get("DISPATCH_TOPIC", "orchestration.dispatch")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))

FAILURE_GRACE_SECS = int(os.environ.get("DISPATCH_FAILURE_GRACE_SECS", "300"))  # 유예: 정상 배분 진행 중으로 보는 시간(오탐 방지)
REWAKE_SECS = int(os.environ.get("DISPATCH_REWAKE_SECS", "120"))          # 대기 중 재알림 최소 간격(10초 폴 스팸 방지)
FAILURE_REWAKE_SECS = int(os.environ.get("DISPATCH_FAILURE_REWAKE_SECS", "900"))  # 실패 표시 뒤 재알림 간격
MAX_READ = 500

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


def read_new(processed: dict[str, int]) -> list[dict]:
    """consume_new.py 로 processed..hw 구간을 읽는다(읽기 전용, 상태 갱신 없음)."""
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(processed, f)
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


def dispatched_ids() -> set[str]:
    ids = set()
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
                if tid:
                    ids.add(tid)
    except FileNotFoundError:
        pass
    return ids


def main() -> int:
    dry = os.environ.get("KEYRING_HOOK_DRY_RUN") == "1" or os.environ.get("HATCH_HOOK_DRY_RUN") == "1"
    os.makedirs(HOOK_STATE_DIR, exist_ok=True)

    hw = partition_hw(TOPIC)
    if not hw:
        print(json.dumps({"decision": "silent", "reason": "redpanda unreachable"}, ensure_ascii=False))
        return 0

    # 처리 완료 포인터. 최초 실행 시에는 레거시(parts.json)를 신뢰하지 않고
    # 0 부터 다시 읽는다. 이미 배분된 건 dispatched.jsonl 로 걸러지므로 안전하고,
    # 레거시 포인터가 이미 지나가 버린 미배분 건(유실)을 되살린다.
    if os.path.exists(PROCESSED):
        processed = {str(k): int(v) for k, v in load_json(PROCESSED, {}).items()}
    else:
        processed = {}  # 마이그레이션: 0 부터. idempotency 는 dispatched.jsonl 이 담당.
    previous = dict(processed)

    events = read_new(processed)
    if not events:
        print(json.dumps({"decision": "silent", "reason": "no new dispatch"}, ensure_ascii=False))
        return 0

    done = dispatched_ids()

    # 파티션별로 정렬, '연속 처리 완료' 지점까지만 포인터를 전진시킨다.
    by_part: dict[str, list[dict]] = {}
    for ev in events:
        by_part.setdefault(str(ev.get("partition")), []).append(ev)

    retries = {} if dry else load_json(RETRIES, {})
    if not isinstance(retries, dict):
        retries = {}

    pending: list[dict] = []
    for part, evs in by_part.items():
        evs.sort(key=lambda e: int(e.get("offset", 0)))
        stop_advance = False
        for ev in evs:
            tid = (ev.get("value") or {}).get("task_id") or ""
            offset = int(ev.get("offset", 0))
            ok = bool(tid) and (tid in done or is_test(tid))
            if ok:
                # 이미 배분됐거나 테스트 레코드 → 배분 대상 아님.
                if not stop_advance:
                    processed[part] = offset + 1
                retries.pop(tid, None)  # 배분 완료 → 재알림 카운트 정리
                continue
            stop_advance = True
            # 미배분: state=queued 만 배분 대상(닫힘 등은 제외).
            if (ev.get("value") or {}).get("state") == "queued":
                pending.append(ev)

    if not dry:
        save_json(PROCESSED, processed)

    if not pending:
        print(json.dumps({"decision": "silent", "reason": "all already dispatched",
                          "payload": {"high_watermark": hw, "previous": previous}},
                         ensure_ascii=False))
        return 0

    # 재알림 관리
    #  - 유예(FAILURE_GRACE_SECS) 안: 정상 배분 진행 중 → REWAKE_SECS 간격으로만 재알림
    #  - 유예를 넘겨도 배분 안 됨: '배분 실패'로 표시 → FAILURE_REWAKE_SECS 간격 재알림
    now = time.time()
    now_iso = datetime.now(KST).isoformat()
    retry_info, failures = {}, []
    pending_now: list[dict] = []
    for ev in pending:
        tid = (ev.get("value") or {}).get("task_id") or ""
        r = retries.get(tid)
        if not isinstance(r, dict) or not r:
            r = {"count": 0, "first_seen": now, "first_seen_iso": now_iso}
        r["first_seen"] = _epoch(r.get("first_seen"), now)
        r.setdefault("first_seen_iso", now_iso)
        age = now - r["first_seen"]
        if age >= FAILURE_GRACE_SECS:
            # 배분 실패로 본다.
            r["flagged"] = True
            failures.append({"task_id": tid, "wake_count": int(r.get("count", 0)),
                             "first_seen": r.get("first_seen_iso"),
                             "age_secs": int(age)})
            if now - _epoch(r.get("last_failure_wake"), 0) < FAILURE_REWAKE_SECS:
                retries[tid] = r
                continue  # 실패 재알림 간격 전 → 이번 폴 조용히 넘김
            r["last_failure_wake"] = now
        else:
            # 정상 대기: 최근에 알렸으면 이번 폴은 건너뛴다(10초 스팸 방지).
            if now - _epoch(r.get("last_wake"), 0) < REWAKE_SECS:
                retries[tid] = r
                continue
        r["count"] = int(r.get("count", 0)) + 1
        r["last_wake"] = now
        retries[tid] = r
        retry_info[tid] = r["count"]
        pending_now.append(ev)

    if not dry:
        # 오래된 task_id 정리(200개 상한).
        if len(retries) > 200:
            for k in sorted(retries, key=lambda x: retries[x].get("first_seen", 0))[:-200]:
                retries.pop(k, None)
        save_json(RETRIES, retries)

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
        "previous": previous,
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
