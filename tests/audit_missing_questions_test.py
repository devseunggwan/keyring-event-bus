#!/usr/bin/env python3
"""audit_missing_questions 요청형 판정 회귀 테스트 — 브로커 없이 순수 로직만 검증.

2026-12-07 실사례: 리포트의 데이터 라벨 "※ 확인 필요:" 를 사용자 질문으로 오탐해
엉뚱한 결정 질문을 자동 발행했다. 판정 규칙을 좁힌 뒤 아래 케이스가 유지되는지 본다.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import importlib.util

spec = importlib.util.spec_from_file_location(
    "audit_missing_questions", os.path.join(ROOT, "scripts", "audit_missing_questions.py"))
amq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(amq)

fail = 0


def check(name, expected, actual):
    global fail
    if expected == actual:
        print(f"PASS | {name}")
    else:
        print(f"FAIL | {name} | expected={expected} actual={actual}")
        fail += 1


def judged(summary):
    ok, _reason = amq.judge({"summary": summary})
    return ok


# (a) 데이터 라벨 — 적발 안 함
check("(a) '※ 확인 필요:' 라벨 미적발", False,
      judged("※ 확인 필요: 국내 공고 대부분이 연봉 '면접 후 결정'이라 금액 확인 불가."))

# (b) 스크리너 데이터 플래그 복합어 — 적발 안 함
check("(b) 단계확인필요/연봉확인필요 미적발", False,
      judged("단계확인필요,연봉확인필요"))

# (c) 선택지 질문 — 적발함
check("(c) '어느 쪽으로 진행할까요?' 적발", True,
      judged("이 중 어느 쪽으로 진행할까요?"))

# (d) 사용자 결정 서술형 요청 — 적발함
check("(d) '사용자 결정이 필요합니다.' 적발", True,
      judged("사용자 결정이 필요합니다."))

# (e) 배포 질문 — 적발함
check("(e) '배포할까요?' 적발", True,
      judged("배포할까요?"))

# (f) -auto 키가 있으면 재적발 안 함 — 프로덕션 헬퍼(note_request_id)를 직접 exercise
have_q = set()
amq.note_request_id(have_q, "req-x", "req-x-auto")
check("(f) '-auto' 키가 원 task_id 로 인식", True, "req-x" in have_q)

# (f-2) 브리지-only questions["req-x-auto"] (토픽 레코드 없음) → have_q 에 원 task_id 반영
bridge_only = {"questions": {"req-x-auto": {"num": 1}}}
check("(f-2) 브리지만 있어도 원 task_id 인식", True,
      "req-x" in amq.bridge_question_task_ids(bridge_only))

# (f-3) 다른 task 는 오염 안 됨
check("(f-3) 다른 task 미포함", False, "req-y" in have_q)

# 추가: needs_user=true 는 여전히 적발
check("needs_user=true 적발", True, amq.judge({"summary": "작업 완료", "needs_user": True})[0])

# 추가: 평범한 리포트 문장은 미적발
check("평범 리포트 문장 미적발", False,
      judged("47건을 수집했고 적합 2건, 검토 14건으로 분류했습니다."))

# 추가: is_definite_request — 라벨은 자동발행 재확인 통과 못 함
check("is_definite_request: 라벨 미통과", False,
      amq.is_definite_request("※ 확인 필요: 연봉 면접 후 결정"))
check("is_definite_request: 질문 통과", True,
      amq.is_definite_request("이 중 어느 쪽으로 진행할까요?"))

# 리뷰 지적 반영: 필요해요/필요함 종결도 judge·is_definite_request 가 일관되게 인정
check("필요해요. 적발", True, judged("결정이 필요해요."))
check("필요함. 적발", True, judged("결정이 필요함."))
check("is_definite_request: 필요해요. 통과", True, amq.is_definite_request("결정이 필요해요."))
check("is_definite_request: 필요함. 통과", True, amq.is_definite_request("결정이 필요함."))

# 리뷰 지적 반영: 콜론 라벨 뒤 같은 문장의 후속 요청은 적발
check("콜론 라벨 뒤 후속 요청 적발", True,
      judged("확인이 필요합니다: 배포 전에 승인이 필요합니다."))

# 리뷰 지적 반영: needs_user=true 는 좁은 재확인 게이트를 통과해 발행됨(폴백 보존)
check("should_publish: needs_user=true + 라벨 summary → 발행", True,
      amq.should_publish({"summary": "※ 확인 필요: 연봉 면접 후 결정", "needs_user": True}))
check("should_publish: needs_user 없음 + 라벨 summary → 미발행", False,
      amq.should_publish({"summary": "※ 확인 필요: 연봉 면접 후 결정"}))
check("should_publish: 확실한 요청 문장 → 발행", True,
      amq.should_publish({"summary": "이 중 어느 쪽으로 진행할까요?"}))

print()
if fail:
    print(f"FAILED {fail} check(s)")
    sys.exit(1)
print("ALL OK")
