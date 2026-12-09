#!/usr/bin/env python3
"""Triage 레인 판정 — 순수 로직(브로커·파일 의존 없음).

triage.sh 가 레코드마다 이 모듈을 불러 lane 을 정한다. 판정을 bash 정규식에서
떼어내 테스트할 수 있게 한 것이 목적이다.

고친 문제(2026-12-08 실사고):
  - 제목+본문 전체를 어간 하나로 훑어서, 사용자가 앞선 질문에 답한 글
    ("바쁘게 보내도 상관없음")의 '보내' 가 external 로 잡혔다.
  - '할까' 하나로 decision 이 잡혀 내부 분석 요청이 결정 질문으로 샜다.

원칙:
  1) 답변·인용문은 external/decision 판정에서 뺀다(보수적으로, 확실할 때만).
  2) external·decision 키워드는 **요청(명령) 형태**로만 매칭한다. 어간 하나로 잡지 않는다.
  3) 확신이 없으면 research 로 둔다(가장 안전한 기본 배분).
"""
from __future__ import annotations

import json
import re
import sys

# --- external: 외부로 실제 나가는 동작의 **요청 형태**만 ---
# '보내' '사야' '예약' 같은 어간·명사 단독은 잡지 않는다.
#   "예약 시스템 만들어줘" → external 아님(build)
#   "바쁘게 보내도" → external 아님
_EXTERNAL_IMPERATIVE = re.compile(
    r"(?:"
    # '사라'/'사줘' 는 낱말 안에서 걸리면 안 된다 — "회사가 사라질" 이 매칭되면
    # 분석 요청이 외부 실행 승인으로 샌다. 앞뒤가 한글이면 낱말 내부로 본다.
    r"(?<![가-힣])사\s*줘|(?<![가-힣])사\s*줄래|(?<![가-힣])사\s*라(?![가-힣])|"
    r"구매해|구매할게|구매하자|"
    r"주문해|주문할게|주문하자|결제해|결제할게|"
    r"예약해|예약할게|예약하자|"
    r"발송해|발송하자|전송해|전송하자|"
    r"보내\s*줘|보내\s*라|보내\s*줄래|보내기|"
    r"전화해|전화\s*걸|전화\s*해\s*줘|"
    r"로그인해|인증해|"
    r"송금해|이체해|입금해|"
    r"취소해|환불해|해지해"
    r")"
)

# external 레인인데 실제 외부 동작 단어가 하나도 없는지 보는 안전장치용(넓게).
_EXTERNAL_ANY = re.compile(
    r"(구매|주문|결제|예약|발송|전송|송금|이체|환불|해지|"
    r"전화|로그인|인증|사\s*줘|보내|배송|택배|쿠팡|네이버페이|카카오페이)"
)

# --- build ---
# 이전 bash 판정은 nocasematch 였다 — 'PDF'·'HEALTH' 같은 대문자 요청이
# research 로 새지 않도록 대소문자를 무시한다.
_BUILD = re.compile(
    r"(만들|작성|문서|pdf|리포트|보고서|앱|코드|구현|개발|정리|스크립트|자동화|리팩터|리팩토링)",
    re.IGNORECASE)

# --- ops ---
_OPS = re.compile(
    r"(확인|점검|상태|삭제|세어|세기|목록|health|모니터|재기동|재시작|로그)",
    re.IGNORECASE)

# --- decision: 하나를 고르는 요청의 **요청 형태**만 ---
# '할까' 단독 금지. 물음표가 붙은 '할까?' 또는 A/B 비교 표현일 때만.
_DECISION = re.compile(
    r"(?:"
    r"골라\s*줘|골라\s*야|골라서|선택해\s*줘|선택할|선택해줘|"
    r"(?<!선)(?<!특)(?<!지)정해\s*줘|(?<!선)(?<!특)(?<!지)정해줘|(?<!선)(?<!특)(?<!지)정해야|"
    r"결정해\s*줘|결정해줘|결정할|결정이\s*필요|"
    r"어느\s*(쪽|걸|것|게)|"
    r"무엇을\s*(고를|선택|할지)|"
    r"[AB]\s*안|"
    # "A/B 중 골라" 처럼 '안' 없이 비교만 하는 형태도 하나를 고르는 요청이다.
    r"[ABab]\s*[/·]\s*[ABab]|"
    r"중\s*골라|"
    r"할까\s*\?"
    r")"
)

# 답변·인용문 판별(보수적): 부모 요청이 있고 + 짧고 + 번호 목록/단답 형태일 때만.
_NUMBERED_LINE = re.compile(r"^\s*\d+\s*[.)]\s*\S", re.MULTILINE)


def looks_like_answer(text: str, context: dict | None) -> bool:
    """앞선 질문에 대한 사용자 답변으로 보이는가 — 확실할 때만 True.

    조건: context.parent_task_id 가 있고, 본문이 400자 이하이며,
          번호 목록(2줄 이상)이거나 아주 짧은 단답(60자 이하)이다.
    """
    ctx = context or {}
    if not ctx.get("parent_task_id"):
        return False
    t = (text or "").strip()
    if not t or len(t) > 400:
        return False
    numbered = _NUMBERED_LINE.findall(t)
    if len(numbered) >= 2:
        return True
    # 번호 목록이 없어도 아주 짧은 한 줄 답변이면 답변으로 본다.
    if len(t) <= 60 and "\n" not in t:
        return True
    return False


# 인용부호 안은 "분석 대상"이지 요청이 아니다 — "\"예약해줘\" 문장을 분석해줘".
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』")


def strip_quoted(text: str) -> str:
    """인용된 구간을 지운다(요청 판정에서 인용문을 빼기 위해)."""
    return _QUOTED.sub(" ", text or "")


def has_external_imperative(text: str) -> bool:
    return bool(_EXTERNAL_IMPERATIVE.search(strip_quoted(text or "")))


def mentions_external_any(text: str) -> bool:
    return bool(_EXTERNAL_ANY.search(text or ""))


def classify(title: str = "", goal: str = "", decision_points=None,
             context: dict | None = None, lane: str | None = None) -> str:
    """레인을 정한다. 명시 lane 이 있으면 그대로(단 빈 값·'null' 은 무시).

    decision_points 가 있으면 external 이 아닌 한 decision 이 우선한다(기존 규칙 유지).
    """
    lane = (lane or "").strip()
    if lane and lane != "null":
        return lane

    text = f"{title or ''} {goal or ''}"

    # 1) 답변·인용문은 외부 실행 판정에서 뺀다 — research 로 안전하게.
    if looks_like_answer(text, context):
        return "research"

    # 2) 키워드는 요청 형태로만.
    if has_external_imperative(text):
        lane = "external"
    elif _BUILD.search(text):
        lane = "build"
    elif _OPS.search(text):
        lane = "ops"
    elif _DECISION.search(text):
        lane = "decision"
    else:
        lane = "research"

    # 3) 사용자가 정할 지점이 있으면, 외부 실행이 아닌 한 decision 이 먼저다.
    try:
        if lane != "external" and decision_points and len(decision_points) > 0:
            lane = "decision"
    except TypeError:
        pass
    return lane


def main() -> int:
    """stdin 으로 {"title","goal","decision_points","context","lane"} JSON 을 받아 lane 한 줄 출력."""
    raw = sys.stdin.read()
    try:
        obj = json.loads(raw or "{}")
    except Exception:
        obj = {}
    lane = classify(
        title=obj.get("title") or "",
        goal=obj.get("goal") or "",
        decision_points=obj.get("decision_points") or [],
        context=obj.get("context") or {},
        lane=obj.get("lane") or "",
    )
    sys.stdout.write(lane)
    return 0


if __name__ == "__main__":
    sys.exit(main())
