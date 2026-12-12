#!/usr/bin/env python3
"""approval_executor.py — 승인됐는데 실행되지 않은 항목을 대화 컨텍스트 없이 실행한다.

왜 이게 필요한가 (2026-12-12 실사고):
  승관님이 디스코드에서 "머지하고 배포까지" 답했는데, 그 답을 실행하는 일은 **콘솔 채팅의
  기억**에 달려 있었다. 그 채팅의 컨텍스트가 갈리거나 감시 훅이 낡은 파일을 읽으면 승인은
  DB 에 `open` 으로 남은 채 영원히 멈춘다. 실제로 PR #36·#39·#41 이 12시간 동안 그랬다.

  해법: 승인은 DB 가 정본이므로, **DB 만 보고 실행하는 크론**을 둔다. 대화가 없어도 돈다.

동작:
  1) `approvals` 에서 state='answered' 이고 executed_at 이 NULL 인 항목을 모은다.
  2) 유예(기본 120초)를 넘긴 것만 실행한다 — 콘솔이 정상 경로로 실행할 시간을 준다.
  3) 아는 종류(merge→PR, deploy→경로)만 실행한다. delete·external-send 는 사람이 봐야 하므로
     건드리지 않고 보고만 한다.
  4) 실행 결과를 executed_at/exec_result 에 남긴다. 실패하면 attempts 를 올려 두고 다음 회에
     재시도하되, 한도(기본 3회)를 넘으면 자동 재시도를 멈추고 사람에게 넘긴다. 브랜치 보호·
     리뷰 요청 변경처럼 재시도로 풀리지 않는 실패를 5분마다 무한 반복하지 않기 위해서다.

종료코드: 0 정상(실행 0건 포함), 1 실행기 자체가 실패.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GATE = os.path.join(HERE, "approval_gate.py")
GRACE = int(os.environ.get("APPROVAL_EXEC_GRACE_SECS", "120"))


def gate(*args: str, timeout: int = 1800) -> tuple[int, str]:
    p = subprocess.run([sys.executable, GATE, *args], capture_output=True, text=True, timeout=timeout)
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


MARKER = "exhausted-notified"


def _first_time_exhausted(items: list[dict], exhausted: list[str]) -> list[str]:
    """이번에 처음 한도에 닿은 항목만 돌려준다.

    한도에 닿은 항목은 executed_at 이 비어 있으므로 매 회 pending 에 계속 잡힌다. 그대로 두면
    5분마다 같은 알림이 온다. 그래서 '중단 알림을 이미 했다'를 DB 표시로 남기고, 처음 한 번만
    보고한다. 사람이 리뷰를 고쳐 다시 실행하면 executed_at 이 채워지며 표시도 의미가 없어진다.
    """
    fresh = []
    for name in exhausted:
        kind, _, target = name.partition(":")
        rc, out = gate("pending", "--older-than-secs", "0", timeout=60)
        hit = None
        try:
            for it in json.loads(out or "{}").get("pending", []):
                if it["kind"] == kind and it["target"] == target:
                    hit = it
                    break
        except Exception:
            pass
        if not hit:
            continue
        if MARKER in (hit.get("last_error") or ""):
            continue
        gate("note", hit["request_id"], "--append", MARKER, timeout=30)
        fresh.append(name)
    return fresh


def main() -> int:
    try:
        rc, out = gate("pending", "--older-than-secs", str(GRACE), timeout=60)
        items = json.loads(out or "{}").get("pending", [])
    except Exception as e:
        print(f"실행기 실패 — pending 조회 불가: {e}", file=sys.stderr)
        return 1
    if not items:
        print("실행할 승인 없음")
        return 0

    ran, failed, skipped, exhausted = [], [], [], []
    for it in items:
        rid, kind, target = it["request_id"], it["kind"], it["target"]
        # 자동 실행 대상이 아닌 종류는 사람 몫으로 남긴다(여기서 아무것도 하지 않는다).
        if kind not in ("merge", "deploy"):
            skipped.append(f"{kind}:{target}")
            continue
        rc, out = gate("run", rid, timeout=1900)
        if rc == 0 and '"ran": true' in out and '"ok": true' in out:
            ran.append(f"{kind}:{target}")
        elif '"exhausted": true' in out:
            exhausted.append(f"{kind}:{target}")
        elif rc == 0 and '"skipped": true' in out:
            skipped.append(f"{kind}:{target}")
        else:
            failed.append(f"{kind}:{target}")

    if ran:
        print("실행 완료: " + ", ".join(ran))
    if failed:
        print("실행 실패(다음 회 재시도): " + ", ".join(failed), file=sys.stderr)
    if exhausted:
        # 같은 '중단'을 5분마다 다시 알리지 않는다 — 처음 멈춘 순간에만 알린다.
        fresh = _first_time_exhausted(items, exhausted)
        if fresh:
            print("자동 재시도 중단(사람 처리 필요): " + ", ".join(fresh))
    if skipped:
        print("사람 처리 필요(자동 실행 제외): " + ", ".join(skipped))
    return 0 if not failed else 0  # 실패해도 크론 자체는 정상 — 재시도는 다음 회


if __name__ == "__main__":
    sys.exit(main())
