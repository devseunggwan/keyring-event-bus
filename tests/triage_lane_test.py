#!/usr/bin/env python3
"""triage 레인 판정 회귀 테스트 — 브로커 없이 순수 로직만.

2026-12-08 실사고: 사용자의 딥인터뷰 답변 "바쁘게 보내도 상관없음" 이 '보내' 로
external 오분류돼 엉뚱한 승인 카드가 떴다. '할까' 로 내부 분석이 decision 으로 샌 건도 있다.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from triage_lane import classify, looks_like_answer, has_external_imperative  # noqa: E402

fail = 0


def check(name, expected, actual):
    global fail
    if expected == actual:
        print(f"PASS | {name}")
    else:
        print(f"FAIL | {name} | expected={expected} actual={actual}")
        fail += 1


# ── 실사고 재현 ────────────────────────────────────────────────
# 1) 딥인터뷰 답변: '보내' 어간이 있어도 external 아님. 번호목록·짧은 답변이면 research.
answer_text = ("1. 바쁘게 보내도 상관없음\n"
               "2. AI로 인한 지형변동\n"
               "3. 회사의 성장인데 이 성장으로 내가 성장할 지 모르겠다")
check("답변(번호목록) -> research",
      "research",
      classify(title="↳ 후속: 답변", goal=answer_text,
               context={"parent_task_id": "req-x"}))
# parent_task_id 없이 같은 본문이면? 번호목록 형태만으로는 답변 단정 안 함 → 보수적으로
#   '보내도' 는 요청형이 아니므로 external 아님. build/ops/decision 키워드도 없어 research.
check("같은 본문(부모 없음) -> external 아님",
      "research",
      classify(title="답변", goal=answer_text, context={}))

# 2) 진짜 보내기 요청 -> external
check("'이거 보내줘' -> external",
      "external", classify(title="이거 보내줘", goal="이거 보내줘"))
check("'보내도' 어간만 -> external 아님",
      "research", classify(title="바쁘게 보내도 상관없음", goal="바쁘게 보내도 상관없음"))

# 3) 3-5년 선정 요청: '할까' 없음, 내부 분석 -> research/build, decision 아님
check("'회사를 선정해줘' -> decision 아님",
      True,
      classify(title="3-5년은 버틸 수 있는 회사를 선정해줘야 합니다",
               goal="3-5년은 버틸 수 있는 회사를 선정해줘야 합니다") in ("research", "build"))

# 4) 명백한 결정 질문 -> decision
check("'A로 할까 B로 할까?' -> decision",
      "decision", classify(title="A로 할까 B로 할까?", goal="A로 할까 B로 할까?"))

# ── external 요청형 세부 ────────────────────────────────────────
for t in ["사줘", "구매해줘", "주문해줘", "예약해줘", "결제해줘", "전송해줘", "발송해줘"]:
    check(f"external 요청형: {t}", "external", classify(title=t, goal=t))
# 명사·어간 단독은 external 아님
for t in ["예약 시스템 만들어줘", "구매 목록 정리해줘", "배송 상태 확인해줘"]:
    check(f"external 아님(명사): {t}", False, has_external_imperative(t))

# ── decision 요청형 세부 ────────────────────────────────────────
check("'골라줘' -> decision", "decision", classify(title="이거 골라줘", goal="이거 골라줘"))
check("'할까' 단독(물음표 없음) -> decision 아님",
      "research", classify(title="이거 할까", goal="이거 할까"))

# ── build / ops ────────────────────────────────────────────────
check("'리포트 작성' -> build", "build", classify(title="리포트 작성해줘", goal="리포트 작성해줘"))
check("'상태 점검' -> ops", "ops", classify(title="서버 상태 점검", goal="서버 상태 점검"))

# ── decision_points 우선 ───────────────────────────────────────
check("decision_points 있으면 decision",
      "decision", classify(title="분석해줘", goal="분석해줘",
                           decision_points=[{"title": "어느쪽?"}]))
check("decision_points 있어도 external 요청은 external",
      "external", classify(title="이거 보내줘", goal="이거 보내줘",
                           decision_points=[{"title": "어느쪽?"}]))

# ── 명시 lane 존중 ─────────────────────────────────────────────
check("명시 lane 유지", "build", classify(title="아무거나", goal="", lane="build"))
check("빈 lane 은 무시", "research", classify(title="아무거나", goal="", lane=""))

# ── looks_like_answer 경계 ─────────────────────────────────────
check("짧은 단답(부모 있음) -> answer", True,
      looks_like_answer("좋아요", {"parent_task_id": "req-x"}))
check("긴 본문(부모 있음) -> answer 아님", False,
      looks_like_answer("가" * 500, {"parent_task_id": "req-x"}))
check("부모 없음 -> answer 아님", False,
      looks_like_answer("1. a\n2. b", {}))

# ── CodeRabbit #25 후속 6건 회귀 ──────────────────────────────
# ③ '사라' 가 낱말 안에서 걸리면 안 된다: "회사가 사라질 가능성을 분석해줘" 는 external 아님.
check("'사라질' 낱말 내부 -> external 아님", False,
      has_external_imperative("회사가 사라질 가능성을 분석해줘"))
check("'사라질' 분석 요청 -> research", "research",
      classify(title="회사가 사라질 가능성을 분석해줘",
               goal="회사가 사라질 가능성을 분석해줘"))
check("'책 사라' 는 external 유지", True, has_external_imperative("책 사라"))
check("'책 사줘' 는 external 유지", True, has_external_imperative("책 사줘"))

# ④ 대문자 PDF·HEALTH 도 기존 분류 유지(nocasematch 회귀 방지).
check("'PDF 만들어줘' -> build", "build",
      classify(title="PDF 만들어줘", goal="PDF 만들어줘"))
check("'HEALTH 점검' -> ops", "ops",
      classify(title="HEALTH 점검", goal="HEALTH 점검"))

# ⑤ A/B 비교형('안' 없이)도 decision.
check("'A/B 중 골라' -> decision", "decision",
      classify(title="A/B 중 골라", goal="A/B 중 골라"))
check("'할까' 단독은 여전히 decision 아님", "research",
      classify(title="이거 할까", goal="이거 할까"))

# ⑥ 인용문은 요청 판정에서 뺀다.
check("인용 '예약해줘' 분석 -> external 아님", False,
      has_external_imperative('"예약해줘" 문장을 분석해줘'))
check("인용 없는 '예약해줘' 는 external", True,
      has_external_imperative("예약해줘"))

# ① · ② dispatcher 안전장치
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import dispatcher as dp  # noqa: E402

# ① 판정 텍스트는 task 재조립이 아니라 classified_text 로 본다.
check("안전장치: classified_text 의 요청을 본다", True,
      dp._external_really({"title": "월간 보고",
                           "context": {"goal": "고객 안내"},
                           "classified_text": "월간 보고\n원하는 것: 고객 안내\n완성본을 고객에게 보내줘"}))
check("안전장치: classified_text 에 요청 없으면 False", False,
      dp._external_really({"title": "회사 동향",
                           "context": {"goal": "회사 동향"},
                           "classified_text": "회사 동향 조사"}))
# 판정 텍스트가 없으면 '모름' → 승인 질문 유지(True).
check("안전장치: classified_text 없으면 True(모름)", True,
      dp._external_really({"title": "월간 보고", "context": {"goal": "고객 안내"}}))
check("안전장치: classified_text 빈 문자열도 True", True,
      dp._external_really({"title": "x", "classified_text": "   "}))

print("----")
print(f"fail={fail}")
sys.exit(1 if fail else 0)
