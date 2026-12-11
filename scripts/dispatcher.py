#!/usr/bin/env python3
"""Triage 결과를 실제 일로 나눈다.

- decision 레인: orchestration.decision_requests 에 넣는다 → 브리지가 디스코드 `q-keyring` 에 버튼과 함께 게시한다.
- research/build/ops 레인: orchestration.dispatch 토픽에 배분 이벤트(state=queued)를 발행하고,
  기존 호환을 위해 state/dispatch.queue.jsonl 에도 한 줄 적는다 → 훅(dispatch-watch)이
  dispatch 토픽 오프셋을 따라가며 새 배분을 깨워 작업 전용 사이드 채팅을 만들고 일을 넘긴다.
- external 레인: 사용자 승인 없이는 아무것도 하지 않는다. decision_requests 로 승인 질문만 올린다.

처리한 triage 레코드는 state/dispatcher.triage.offsets.json 파티션 오프셋 포인터로 따라간다
(매 폴마다 토픽 전체 재읽기 O(n) → 새 레코드만). 처리 성공 후에만 포인터를 전진시킨다.
dispatch 이벤트에는 idempotency_key(triage:<partition>:<offset>)를 실어 중복 발행을 막는다.

큐 파일(dispatch.queue.jsonl·dispatched.jsonl)은 회전시켜 무한 append 를 막는다(rotate_queue_files).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone, timedelta

def _bus_root() -> str:
    """Harness root: KEYRING_BUS_ROOT if set, else the checkout this file lives in."""
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()

# 버스 시스템 값(라벨·세션·제목)은 영어 단일 출처(scripts/vocab.py)를 쓴다.
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import vocab  # noqa: E402

STATE = os.path.join(ROOT, "state")
OFFS = os.path.join(STATE, "dispatcher.triage.offsets.json")
QUEUE = os.path.join(STATE, "dispatch.queue.jsonl")
DISPATCHED = os.path.join(STATE, "dispatched.jsonl")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))

# 큐/배분 기록 상한: 최근 N줄만 남긴다(무한 append 방지). 초과분은 .1 로 밀어 보관.
QUEUE_MAX_LINES = 1000
DISPATCHED_MAX_LINES = 2000

# 검증용 접두. `req-` 는 실제 디스코드 요청의 정식 접두라 여기에 넣지 않는다.
TEST_PREFIX = ("e2e-", "test-", "test_", "audit-", "audit_", "verify", "smoke", "live-", "probe")


def _is_test(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX)


def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def produce(topic: str, payload: dict) -> None:
    subprocess.run(["rpk", "topic", "produce", topic, "-f", "%v"],
                   input=json.dumps(payload, ensure_ascii=False).encode(),
                   env=dict(os.environ, RPK_BROKERS=BROKERS), check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def consume_new(offsets: dict) -> list[dict]:
    """consume_new.py 로 새 triage 레코드만 읽는다(오프셋 포인터, 읽기 전용)."""
    helper = os.path.join(ROOT, "scripts", "consume_new.py")
    p = subprocess.run([helper, "orchestration.triage", OFFS, "--max", "200"],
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


def rotate_lines(path: str, max_lines: int) -> None:
    """텍스트 파일이 max_lines 를 넘으면 최근 max_lines 만 남기고 나머지는 .1 로 보관.

    record_dispatch.py 가 dispatched.jsonl 에 append 할 때 잡는 것과 **같은 락**을 잡는다.
    회전이 그 사이에 append 된 배분 기록을 통째로 잃지 않게 한다(#11).
    """
    import fcntl
    lock_path = os.path.join(STATE, ".dispatched.lock") if os.path.abspath(path) == os.path.abspath(DISPATCHED) \
        else path + ".lock"
    lf = None
    try:
        lf = open(lock_path, "w")
        fcntl.flock(lf, fcntl.LOCK_EX)
        if not os.path.exists(path):
            return
        with open(path) as f:
            lines = f.readlines()
        if len(lines) <= max_lines:
            return
        keep = lines[-max_lines:]
        # 이전 .1 백업은 밀어낸다(한 세대만 보관).
        try:
            os.replace(path + ".1", path + ".2")
        except FileNotFoundError:
            pass
        with open(path + ".1", "w") as f:
            f.writelines(lines[:-max_lines])
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.writelines(keep)
        os.replace(tmp, path)
    except Exception:
        pass
    finally:
        if lf is not None:
            try:
                import fcntl as _f
                _f.flock(lf, _f.LOCK_UN)
                lf.close()
            except Exception:
                pass


def rotate_queue_files() -> None:
    rotate_lines(QUEUE, QUEUE_MAX_LINES)
    rotate_lines(DISPATCHED, DISPATCHED_MAX_LINES)


def decision_requests(task: dict, lane: str, why: str) -> list[dict]:
    """작업의 결정 지점마다 결정 질문을 만든다. 지점이 없으면 승인 질문 1건.
    task["context"](사용자 라벨 파싱 결과)가 있으면 v2 필드로 그대로 싣는다.
    """
    tid = task.get("task_id") or "unknown"
    title = task.get("title") or tid
    dps = task.get("decision_points") or []
    ctx = task.get("context") or {}

    def _v2_extra(base: dict) -> dict:
        for k in ("why", "facts", "options", "recommended", "recommended_reason",
                  "if_no_decision", "deadline", "link"):
            if ctx.get(k) and not base.get(k):
                base[k] = ctx[k]
        return base

    out = []
    if isinstance(dps, list) and dps:
        n = len(dps)
        for i, q in enumerate(dps):
            if not isinstance(q, dict):
                continue
            suffix = f" ({i+1}/{n})" if n > 1 else ""
            base = {
                "request_id": f"{tid}-dp{i+1}",
                "task_id": tid,
                "title": (q.get("title") or vocab.TITLE_DECISION_N.format(title=title, i=i+1)) + suffix,
                "body": q.get("body") or q.get("question") or why,
                "options": q.get("options") or [],
                "recommended": q.get("recommended"),
                "link": q.get("link"),
                "session": f"{vocab.SESSION_PREFIX_TASK}{tid}",
                "why": q.get("why"), "facts": q.get("facts"),
                "recommended_reason": q.get("recommended_reason"),
                "if_no_decision": q.get("if_no_decision"),
                "deadline": q.get("deadline"),
                "dp_index": i + 1, "dp_total": n,
            }
            out.append(_v2_extra({k: v for k, v in base.items() if v not in (None, "", [])}))
    if out:
        return out
    base = {
        "request_id": f"{tid}-approve",
        "task_id": tid,
        "title": vocab.TITLE_DECISION_APPROVAL.format(title=title),
        "body": why,
        "options": [{"label": vocab.DECISION_APPROVE, "note": vocab.NOTE_APPROVE},
                    {"label": vocab.DECISION_HOLD, "note": vocab.NOTE_HOLD},
                    {"label": vocab.DECISION_CANCEL, "note": vocab.NOTE_CANCEL}],
        "recommended": vocab.DECISION_APPROVE,
        "session": f"{vocab.SESSION_PREFIX_TASK}{tid}",
    }
    return [_v2_extra(base)]


def _load_offsets_with_migration() -> dict:
    """오프셋 파일을 읽는다. 없고 이전 버전의 seen.json 이 있으면 그 항목으로 시드한다(#16).
    이전 dispatcher 는 state/dispatcher.seen.json 에 처리한 (p:o) 를 모았다."""
    if os.path.exists(OFFS):
        return load_json(OFFS, {})
    legacy = os.path.join(STATE, "dispatcher.seen.json")
    seed: dict[str, int] = {}
    for k in load_json(legacy, []) or []:
        try:
            p, o = str(k).split(":")
            seed[str(p)] = max(seed.get(str(p), 0), int(o) + 1)
        except Exception:
            continue
    if seed:
        save_json(OFFS, seed)
    return seed


def _external_really(task: dict) -> bool:
    """external 레인인데 실제로 외부로 나가는 요청이 있는가 — 안전장치.

    판정은 **레인을 정한 바로 그 텍스트**(triage 의 classified_text)로 한다.
    task 의 title·context.goal 로 다시 조립하면, 브리지가 "원하는 것: …" 만
    context.goal 에 넣고 실제 본문은 top-level goal 에 둔 경우 요청 문장이
    통째로 사라져 승인 질문이 조용히 없어진다.

    classified_text 가 없으면 **모름**으로 보고 True(승인 질문 유지)를 돌려준다.
    "텍스트가 없다"는 "외부 요청이 없다"는 증거가 아니다.
    """
    classified = task.get("classified_text")
    if not isinstance(classified, str) or not classified.strip():
        return True
    try:
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        from triage_lane import has_external_imperative
        return has_external_imperative(classified)
    except Exception:
        # 모듈을 못 읽으면 안전하게 '실행 동작 있음'으로 보고 기존 동작을 유지한다.
        return True


def _dispatch_normal(tid: str, lane: str, task: dict, rec: dict) -> None:
    """research/build/ops 를 큐 파일 + dispatch 토픽으로 배분한다."""
    entry = {"task_id": tid, "lane": lane, "title": task["title"],
             "partition": rec.get("partition"), "offset": rec.get("offset"),
             "queued_at": datetime.now(KST).isoformat()}
    with open(QUEUE, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    dispatch_evt = {
        "task_id": tid,
        "lane": lane,
        "title": task["title"],
        "goal": (task.get("context") or {}).get("goal") or task.get("goal") or "",
        "decision_points": task.get("decision_points") or [],
        "context": task.get("context") or {},
        "state": "queued",
        "idempotency_key": f"triage:{rec.get('partition')}:{rec.get('offset')}",
        "source": {"topic": "orchestration.triage",
                   "partition": rec.get("partition"), "offset": rec.get("offset")},
        "queued_at": entry["queued_at"],
        "ts": datetime.now(KST).isoformat(),
    }
    produce("orchestration.dispatch", dispatch_evt)


def main() -> int:
    os.makedirs(STATE, exist_ok=True)
    offs = _load_offsets_with_migration()
    handled = 0

    for rec in consume_new(offs):
        part = str(rec.get("partition"))
        nxt = int(rec.get("offset", 0)) + 1
        t = rec.get("parsed") or {}
        tid = t.get("task_id") or "unknown"
        lane = (t.get("lane") or "research").strip()

        # E2E/테스트 레코드는 배분하지 않는다(이미 triage 토픽에 들어온 과거분 방어).
        if _is_test(tid):
            print(f"dispatch {tid}: skip test", flush=True)
            offs[part] = nxt
            save_json(OFFS, offs)
            continue

        task = {"task_id": tid, "title": t.get("title") or tid,
                "decision_points": t.get("decision_points") or [],
                "context": t.get("context") or {},
                # 레인 판정 근거와 출처를 끝까지 들고 간다(안전장치가 재조립하지 않게).
                "classified_text": t.get("classified_text"),
                "lane_explicit": bool(t.get("lane_explicit"))}

        if lane == "decision":
            for q in decision_requests(task, lane, t.get("title") or "결정이 필요합니다."):
                produce("orchestration.decision_requests", q)
            print(f"dispatch {tid}: decision -> discord", flush=True)
        elif lane == "external" and not task["lane_explicit"] and not _external_really(task):
            # 안전장치: **추론된** external 인데 판정 텍스트에 외부로 나가는 요청이 없으면
            # 승인 질문을 만들지 않고 일반 배분으로 떨어뜨린다(오분류가 승인 카드로 새는 것 방지).
            # 사용자·크론이 직접 지정한 external 은 건드리지 않는다 — OPERATIONS.md 의
            # "명시 레인은 키워드 판정을 건너뛴다" 규칙을 지킨다.
            _dispatch_normal(tid, "research", task, rec)
            print(f"dispatch {tid}: external(no-op) -> research (safety)", flush=True)
        elif lane == "external":
            for q in decision_requests(task, lane, "외부로 나가는 일입니다. 사용자 승인이 필요합니다."):
                produce("orchestration.decision_requests", q)
            print(f"dispatch {tid}: external -> approval question", flush=True)
        else:
            _dispatch_normal(tid, lane, task, rec)
            print(f"dispatch {tid}: {lane} -> queue + dispatch topic", flush=True)

        # 처리 성공 → 포인터 전진
        offs[part] = nxt
        save_json(OFFS, offs)
        handled += 1

    rotate_queue_files()
    print(f"dispatcher: {handled} new triage record(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
