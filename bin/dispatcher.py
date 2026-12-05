#!/usr/bin/env python3
"""Triage 결과를 실제 일로 나눈다.

- decision 레인: orchestration.decision_requests 에 넣는다 → 브리지가 디스코드 `q-keyring` 에 버튼과 함께 게시한다.
- research/build/ops 레인: state/dispatch.queue.jsonl 에 적는다 → 훅(orchestrator_dispatch_watch)이 깨어나
  작업 전용 사이드 채팅을 만들고 일을 넘긴다.
- external 레인: 사용자 승인 없이는 아무것도 하지 않는다. decision_requests 로 승인 질문만 올린다.

처리한 triage 레코드는 state/dispatcher.seen.json 에 (partition:offset) 으로 남긴다.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta

ROOT = os.path.expanduser("~/workspace/orchestrator")
STATE = os.path.join(ROOT, "state")
SEEN = os.path.join(STATE, "dispatcher.seen.json")
QUEUE = os.path.join(STATE, "dispatch.queue.jsonl")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))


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


def consume(topic: str) -> list[dict]:
    """consume_all.sh 로 high_watermark 만큼만 읽어 즉시 끝낸다."""
    helper = os.path.join(ROOT, "bin", "consume_all.sh")
    p = subprocess.run([helper, topic], capture_output=True,
                       env=dict(os.environ, RPK_BROKERS=BROKERS))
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


def decision_requests(task: dict, lane: str, why: str) -> list[dict]:
    """작업의 결정 지점마다 결정 질문을 만든다. 지점이 없으면 승인 질문 1건."""
    tid = task.get("task_id") or "unknown"
    title = task.get("title") or tid
    dps = task.get("decision_points") or []
    out = []
    if isinstance(dps, list) and dps:
        for i, q in enumerate(dps):
            if not isinstance(q, dict):
                continue
            out.append({
                "request_id": f"{tid}-dp{i+1}",
                "task_id": tid,
                "title": q.get("title") or f"{title} — 결정 {i+1}",
                "body": q.get("body") or q.get("question") or why,
                "options": q.get("options") or [],
                "recommended": q.get("recommended"),
                "link": q.get("link"),
                "session": f"작업 {tid}",
            })
    if out:
        return out
    return [{
        "request_id": f"{tid}-approve",
        "task_id": tid,
        "title": f"{title} — 진행할까요?",
        "body": why,
        "options": [{"label": "진행", "note": "맡긴 대로 실행"},
                    {"label": "보류", "note": "지금은 하지 않음"},
                    {"label": "취소", "note": "이 작업을 끝냄"}],
        "recommended": "진행",
        "session": f"작업 {tid}",
    }]


def main() -> int:
    os.makedirs(STATE, exist_ok=True)
    seen = load_json(SEEN, [])
    handled = 0

    for rec in consume("orchestration.triage"):
        key = f"{rec.get('partition')}:{rec.get('offset')}"
        if key in seen:
            continue
        t = rec.get("parsed") or {}
        tid = t.get("task_id") or "unknown"
        lane = (t.get("lane") or "research").strip()

        task = {"task_id": tid, "title": t.get("title") or tid,
                "decision_points": t.get("decision_points") or []}

        if lane == "decision":
            for q in decision_requests(task, lane, t.get("title") or "결정이 필요합니다."):
                produce("orchestration.decision_requests", q)
            print(f"dispatch {tid}: decision -> discord", flush=True)
        elif lane == "external":
            for q in decision_requests(task, lane, "외부로 나가는 일입니다. 사용자 승인이 필요합니다."):
                produce("orchestration.decision_requests", q)
            print(f"dispatch {tid}: external -> approval question", flush=True)
        else:
            entry = {"task_id": tid, "lane": lane, "title": task["title"],
                     "partition": rec.get("partition"), "offset": rec.get("offset"),
                     "queued_at": datetime.now(KST).isoformat()}
            with open(QUEUE, "a") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            print(f"dispatch {tid}: {lane} -> queue", flush=True)

        seen.append(key)
        save_json(SEEN, seen)
        handled += 1

    print(f"dispatcher: {handled} new triage record(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
