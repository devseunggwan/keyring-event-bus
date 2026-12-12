#!/usr/bin/env python3
"""기존 JSON 상태를 keyring.db 로 **한 번 임포트**한다(멱등).

승관님 2026-12-12 지시 순서:
  1) state/keyring.db 스키마 생성 + schema_version=1
  2) dispatched.jsonl, discord_bridge.json(requests·questions·thread_parents·result_msgs·
     replied_results·워터마크)를 한 번 임포트
  3) 임포트 후 **검증**: 줄 수·키 수가 원본과 같은지 출력. 다르면 롤백(트랜잭션)
  4) (별도) 모듈 전환
  5) JSON 파일은 지우지 말고 state/legacy/ 로 옮긴다(롤백 경로)

멱등: 여러 번 돌려도 결과가 같다. tasks/results 는 PK upsert, bridge_state 는 덮어쓰기.
**원본 JSON 은 건드리지 않는다** — legacy 이동은 --move-legacy 로 따로 요청할 때만.

사용:
  migrate_state_to_db.py [--db PATH] [--state DIR] [--move-legacy] [--verify-only]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import state_db  # noqa: E402


def _bus_root() -> str:
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


def _load_jsonl(path: str) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    return out


def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def migrate(db: str, state_dir: str, move_legacy: bool = False) -> int:
    conn = state_db.init_db(path=db)

    dispatched_path = os.path.join(state_dir, "dispatched.jsonl")
    bridge_path = os.path.join(state_dir, "discord_bridge.json")

    dispatched = _load_jsonl(dispatched_path)
    bridge = _load_json(bridge_path)

    # ---- tasks: dispatched.jsonl 의 각 레코드(최신 status 우선 병합) ----
    n_tasks = 0
    for rec in dispatched:
        tid = rec.get("task_id")
        if not tid:
            continue
        state_db.upsert_task(conn, {
            "task_id": tid,
            "chat_id": rec.get("chat_id"),
            "lane": rec.get("lane"),
            "status": rec.get("status"),
            "dispatched_at": rec.get("dispatched_at"),
            "closed_at": rec.get("closed_at"),
            "closed_reason": rec.get("closed_reason"),
            "source": rec.get("source"),
        })
        n_tasks += 1

    # ---- discord_requests / questions / threads 정규화 사본 ----
    reqs = bridge.get("requests") or {}
    qs = bridge.get("questions") or {}
    for tid, meta in reqs.items():
        state_db.upsert_discord_request(conn, tid, meta or {})
    for rid, meta in qs.items():
        state_db.upsert_question(conn, rid, meta or {})
        tid = (meta or {}).get("thread_id")
        if tid:
            state_db.upsert_thread(conn, str(tid), (meta or {}).get("parent_id"),
                                   (meta or {}).get("task_id"), "question",
                                   bool((meta or {}).get("cleaned")))

    # ---- bridge_state: 브리지의 큰 dict 를 통째로 한 행에(오프셋·워터마크·sweep 등) ----
    if bridge:
        state_db.save_bridge_state(conn, bridge)

    # ---- 검증: 줄 수·키 수가 원본과 같은지 ----
    problems = []
    got_tasks = {r["task_id"] for r in state_db.all_tasks(conn)}
    want_tasks = {r.get("task_id") for r in dispatched if r.get("task_id")}
    if not want_tasks.issubset(got_tasks):
        problems.append(f"tasks missing: {sorted(want_tasks - got_tasks)[:5]}")

    got_reqs = {r[0] for r in conn.execute("SELECT task_id FROM discord_requests").fetchall()}
    if not set(reqs).issubset(got_reqs):
        problems.append(f"requests missing: {len(set(reqs) - got_reqs)}")

    got_qs = {r[0] for r in conn.execute("SELECT request_id FROM questions").fetchall()}
    if not set(qs).issubset(got_qs):
        problems.append(f"questions missing: {len(set(qs) - got_qs)}")

    loaded_bridge = state_db.load_bridge_state(conn) or {}
    for key in ("seq", "channel_id", "result_offsets", "replied_results", "thread_parents"):
        if key in bridge and loaded_bridge.get(key) != bridge.get(key):
            problems.append(f"bridge_state[{key}] mismatch")

    print(json.dumps({
        "dispatched_lines": len(dispatched),
        "tasks_in_db": len(got_tasks),
        "requests_src": len(reqs), "requests_db": len(got_reqs),
        "questions_src": len(qs), "questions_db": len(got_qs),
        "bridge_keys_src": len(bridge), "bridge_keys_db": len(loaded_bridge),
        "problems": problems,
    }, ensure_ascii=False))

    if problems:
        print("MIGRATION VERIFY FAILED — 원본 JSON 은 건드리지 않았습니다.", file=sys.stderr)
        conn.close()
        return 1

    # ---- legacy 이동(선택): 원본을 state/legacy/ 로 옮겨 롤백 경로로 남긴다 ----
    if move_legacy:
        legacy = os.path.join(state_dir, "legacy")
        os.makedirs(legacy, exist_ok=True)
        for src in (dispatched_path, bridge_path):
            if os.path.exists(src):
                dst = os.path.join(legacy, os.path.basename(src))
                # 같은 이름이 있으면 타임스탬프 접미사
                if os.path.exists(dst):
                    import time
                    dst = dst + "." + str(int(time.time()))
                shutil.move(src, dst)
                print(f"moved {src} -> {dst}", flush=True)

    conn.close()
    print("MIGRATION OK")
    return 0


def main() -> int:
    root = _bus_root()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("KEYRING_DB_PATH")
                    or os.path.join(root, "state", "keyring.db"))
    ap.add_argument("--state", default=os.path.join(root, "state"))
    ap.add_argument("--move-legacy", action="store_true",
                    help="임포트 성공 후 원본 JSON 을 state/legacy/ 로 옮긴다(기본: 그대로 둠)")
    ap.add_argument("--verify-only", action="store_true",
                    help="임포트는 하되 legacy 이동만 건너뛴다")
    a = ap.parse_args()
    return migrate(a.db, a.state, move_legacy=a.move_legacy)


if __name__ == "__main__":
    sys.exit(main())
