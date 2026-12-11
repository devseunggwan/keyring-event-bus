#!/usr/bin/env python3
"""버스 시스템 값 영어화 + 화면 한글 표시 회귀 테스트 (브로커·디스코드 불필요).

검증:
  A. dispatcher 가 만드는 결정 질문 payload 의 시스템 값(session·recommended·option
     label/note·title 접미어)이 전부 ASCII(영어)다. 사용자 원문(title/body/why)은
     한글이어도 통과한다(번역 금지 확인).
  B. audit 이 만드는 자동 질문 payload 도 시스템 값이 ASCII 다.
  C. 브리지 표시 함수(display_label/display_note/display_title/display_session/
     display_auto_decision)가 payload 의 영어 code 를 한글로 되돌린다 → 승관님 화면은 그대로.
  D. 과거 한글 값(진행/보류/취소)을 읽을 때 normalize_decision 이 영어로 정규화한다.
"""
from __future__ import annotations

import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


vocab = load("vocab", "scripts/vocab.py")
dispatcher = load("dispatcher", "scripts/dispatcher.py")
audit = load("audit_missing_questions", "scripts/audit_missing_questions.py")

fails = 0


def check(name, got, want):
    global fails
    if got != want:
        print(f"FAIL {name}: got {got!r} want {want!r}")
        fails += 1
    else:
        print(f"ok   {name}")


def is_ascii(v) -> bool:
    if v is None:
        return True
    return str(v).isascii()


def system_values_ascii(q: dict) -> list:
    """payload 의 **시스템 값**만 모아 ASCII 여부를 본다. 사용자 원문(title/body/why/summary)은 제외."""
    vals = [q.get("session"), q.get("recommended")]
    for o in (q.get("options") or []):
        if isinstance(o, dict):
            vals.append(o.get("label"))
            vals.append(o.get("note"))
            vals.append(o.get("impact"))
    return [v for v in vals if v is not None]


# ---------------------------------------------------------------- A. dispatcher 승인 질문
task = {"task_id": "req-test", "title": "레포 PR 정리", "why": "열린 PR 이 쌓였습니다", "lane": "decision"}
qs = dispatcher.decision_requests(task, "decision", "열린 PR 이 쌓였습니다")
check("A dispatcher 질문 빌더 결과", bool(qs), True)
q = qs[0]
check("A session 접두어 task:", q.get("session"), "task:req-test")
check("A recommended=approve", q.get("recommended"), vocab.DECISION_APPROVE)
check("A option0 label=approve", q["options"][0]["label"], vocab.DECISION_APPROVE)
check("A title 접미어 영어(approval needed)", "approval needed" in q.get("title", ""), True)
check("A 사용자 제목 보존(한글)", "레포 PR 정리" in q.get("title", ""), True)
check("A 시스템 값 전부 ASCII", all(is_ascii(v) for v in system_values_ascii(q)), True)

# ---------------------------------------------------------------- B. audit 자동 질문
import subprocess as _sp  # noqa: E402
_orig_run = audit.subprocess.run
captured = {}


class _FakeRun:
    returncode = 0

    def __init__(self, cmd, input=None, capture_output=True, env=None):
        captured["payload"] = input

    @property
    def stdout(self):
        return b""

    @property
    def stderr(self):
        return b""


audit.subprocess.run = lambda *a, **k: _FakeRun(*a, **k)
try:
    audit.auto_publish("req-auto-test", "이 중 어느 쪽으로 진행할까요?")
finally:
    audit.subprocess.run = _orig_run
import json  # noqa: E402
aq = json.loads(captured["payload"].decode())
check("B audit session 접두어 audit:", aq.get("session"), "audit:req-auto-test")
check("B audit recommended=approve", aq.get("recommended"), vocab.DECISION_APPROVE)
check("B audit 시스템 값 전부 ASCII", all(is_ascii(v) for v in system_values_ascii(aq)), True)

# ---------------------------------------------------------------- C. 표시 되돌리기(한글)
check("C display_label approve→진행", vocab.display_label("approve"), "진행")
check("C display_label hold→보류", vocab.display_label("hold"), "보류")
check("C display_label cancel→취소", vocab.display_label("cancel"), "취소")
check("C display_note run as asked→맡긴 대로 실행", vocab.display_note("run as asked"), "맡긴 대로 실행")
check("C display_title 접미어", vocab.display_title("레포 PR 정리 — approval needed"), "레포 PR 정리 — 진행할까요?")
check("C display_title 결정 N", vocab.display_title("레포 PR 정리 — decision 1"), "레포 PR 정리 — 결정 1")
check("C display_session task:", vocab.display_session("task:req-x"), "작업 req-x")
check("C display_session audit:", vocab.display_session("audit:req-x"), "자동 적발 req-x")
check("C display_auto_decision cancel", vocab.display_auto_decision("cancel"), "취소")
check("C display_auto_decision hold", vocab.display_auto_decision("hold (awaiting user decision)"), "보류(사용자 결정 대기)")
check("C display_auto_decision proceed", vocab.display_auto_decision("proceed with recommended: B안"), "권장안으로 진행: B안")
# 사용자가 정의한 옵션 라벨(영어 code 아님)은 표시에서 그대로 둔다.
check("C 모르는 라벨 그대로", vocab.display_label("커스텀 선택"), "커스텀 선택")

# ---------------------------------------------------------------- D. 과거 값 정규화
check("D normalize 진행→approve", vocab.normalize_decision("진행"), "approve")
check("D normalize 보류→hold", vocab.normalize_decision("보류"), "hold")
check("D normalize 취소→cancel", vocab.normalize_decision("취소"), "cancel")
check("D normalize 자유서술 그대로", vocab.normalize_decision("파티션 추적 확인"), "파티션 추적 확인")
check("D normalize 이미 영어 그대로", vocab.normalize_decision("approve"), "approve")

print()
if fails:
    print(f"FAILED {fails} check(s)")
    sys.exit(1)
print("ALL OK")
