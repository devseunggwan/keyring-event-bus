#!/usr/bin/env python3
"""status_vocab 공유 회귀 테스트 — 브로커 없이 순수 로직만 검증.

missing_result_scan.py 와 chat_reaper.py 가 같은 종료 어휘 집합을 쓰는지,
그리고 `done` 을 종료로 오해하지 않는지 확인한다.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from status_vocab import is_closed_status, is_done_status, normalize  # noqa: E402

fail = 0


def check(name, expected, actual):
    global fail
    if expected == actual:
        print(f"PASS | {name}")
    else:
        print(f"FAIL | {name} | expected={expected} actual={actual}")
        fail += 1


# 종료 어휘
for s in ["closed", "cancelled", "canceled", "abandoned", "test-closed",
          "answered-in-chat", "answered-in-console", "answered-in-discord-thread"]:
    check(f"closed: {s}", True, is_closed_status(s))
# 종료가 아님
for s in ["done", "dispatched", "none", "", None, "running", "queued", "in-progress"]:
    check(f"not closed: {s!r}", False, is_closed_status(s))
# done 은 '결과 있어야 함' 표기
check("done is done_status", True, is_done_status("done"))
check("Done (case) is done_status", True, is_done_status("Done"))
check("closed is not done_status", False, is_done_status("closed"))
check("normalize None", "", normalize(None))

print("----")
print(f"fail={fail}")
sys.exit(0 if fail == 0 else 1)
