#!/usr/bin/env python3
"""이벤트버스에 실리는 **시스템 값**의 단일 출처(single source of truth).

배경(2026-12-12, 승관님 "이벤트버스에 한글 전부 정리" → "시스템 값만 영어로"):
버스 payload 의 시스템 생성 값(옵션 라벨·권장안·세션 접두어·제목 접미어·note)은
영어로 통일한다. **사용자가 쓴 원문(title/body/why/summary·자유서술 답·사용자가
정의한 옵션 라벨)은 번역하지 않는다** — 그건 시스템 값이 아니다.

디스코드 화면(승관님이 매일 보는 버튼·선택지·답변 확인)은 한글로 유지한다.
그래서 payload 에는 영어 code 만 싣고, 브리지가 **표시 직전**에 이 파일의
`display_*()` 함수로 한글 표시 문구로 되돌린다. 버스엔 영어, 화면엔 한글.

과거 레코드에는 한글 값(`"진행"`/`"보류"`/`"취소"`)이 남아 있을 수 있다.
소급 수정하지 않고, **읽을 때** `normalize_decision()` 으로 영어로 정규화한다.
"""
from __future__ import annotations

# ---------------------------------------------------------------- 시스템 코드(버스 값, 영어)
DECISION_APPROVE = "approve"     # 옛 "진행"
DECISION_HOLD = "hold"           # 옛 "보류"
DECISION_CANCEL = "cancel"       # 옛 "취소"

# 세션 접두어: 옛 "작업 {tid}" / "자동 적발 {tid}" → "task:{tid}" / "audit:{tid}"
SESSION_PREFIX_TASK = "task:"
SESSION_PREFIX_AUDIT = "audit:"

# 자동 생성 승인 질문의 제목 접미어(영어). {title}/{i} 는 호출부에서 채운다.
TITLE_DECISION_APPROVAL = "{title} — approval needed"   # 옛 "— 진행할까요?"
TITLE_DECISION_N = "{title} — decision {i}"             # 옛 "— 결정 {i}"
TITLE_AUDIT_FALLBACK = "{tid} — decision needed"        # 옛 "{tid} 결정 필요"

# 옵션 note/impact(영어) — 시스템 기본 승인 질문에만 쓴다.
# 키가 서로 겹치지 않게 두어 표시 매핑이 충돌하지 않게 한다.
NOTE_APPROVE = "run as asked"          # dispatcher 진행 → 표시 "맡긴 대로 실행"
NOTE_HOLD = "do not run now"           # dispatcher 보류 → 표시 "지금은 하지 않음"
NOTE_CANCEL = "close this task"        # dispatcher 취소 → 표시 "이 작업을 끝냄"
NOTE_AUDIT_APPROVE = "run as requested"  # audit 진행 → 표시 "맡긴 대로 진행"
NOTE_AUDIT_HOLD = "hold for now"         # audit 보류 → 표시 "지금은 하지 않음"

# ---------------------------------------------------------------- 표시 라벨(화면, 한글)
# 브리지가 디스코드 버튼·본문·답변 확인에 쓸 한글 표시 문구.
DISPLAY_LABELS = {
    DECISION_APPROVE: "진행",
    DECISION_HOLD: "보류",
    DECISION_CANCEL: "취소",
}
DISPLAY_NOTES = {
    NOTE_APPROVE: "맡긴 대로 실행",
    NOTE_HOLD: "지금은 하지 않음",
    NOTE_CANCEL: "이 작업을 끝냄",
    NOTE_AUDIT_APPROVE: "맡긴 대로 진행",
    NOTE_AUDIT_HOLD: "지금은 하지 않음",
}

# ---------------------------------------------------------------- 과거 값 읽기 정규화
# 과거 레코드의 한글 시스템 값을 읽을 때 영어 코드로 되돌린다(새로 쓰는 값만 영어).
LEGACY_DECISION_MAP = {
    "진행": DECISION_APPROVE,
    "보류": DECISION_HOLD,
    "취소": DECISION_CANCEL,
}


def normalize_decision(value):
    """결정 값(과거 한글 포함)을 영어 코드로 정규화한다. 모르는 값·사용자 원문은 그대로.

    None 안전. 앞뒤 공백을 지우고 매핑에 있으면 영어 코드로 바꾼다. 매핑에 없는
    값(자유서술 답·사용자가 정의한 옵션 라벨)은 번역하지 않고 그대로 돌려준다.
    """
    if value is None:
        return value
    s = str(value).strip()
    return LEGACY_DECISION_MAP.get(s, value)


def display_label(value):
    """payload 의 영어 코드를 디스코드 버튼용 한글 라벨로 되돌린다. 모르는 값은 그대로."""
    if value is None:
        return value
    return DISPLAY_LABELS.get(str(value).strip(), value)


def display_note(value):
    """payload 의 영어 note/impact 를 화면용 한글 문구로 되돌린다. 모르는 값은 그대로."""
    if value is None:
        return value
    return DISPLAY_NOTES.get(str(value).strip(), value)


# ---------------------------------------------------------------- 화면 표시용 제목·세션 되돌리기
# 버스 payload 의 제목·세션 접미어는 영어지만, 디스코드 화면은 예전 한글 그대로 보여 준다.
# 순서가 중요하다: 구체 문자열을 먼저 바꾼 뒤 일반 접미어를 바꾼다.
_TITLE_DISPLAY = [
    (" — approval needed", " — 진행할까요?"),
    (" — decision needed", " — 결정 필요"),
    (" — decision ", " — 결정 "),
]
_SESSION_DISPLAY = [
    ("task:", "작업 "),
    ("audit:", "자동 적발 "),
]


def display_title(title):
    """payload 의 영어 제목 접미어를 화면용 한글로 되돌린다(사용자 제목 앞부분은 그대로)."""
    if not isinstance(title, str):
        return title
    out = title
    for eng, kor in _TITLE_DISPLAY:
        out = out.replace(eng, kor)
    return out


def display_session(session):
    """payload 의 영어 세션 접두어(task:/audit:)를 화면용 한글로 되돌린다."""
    if not isinstance(session, str):
        return session
    for eng, kor in _SESSION_DISPLAY:
        if session.startswith(eng):
            return kor + session[len(eng):]
    return session


def display_auto_decision(value):
    """자동 적용 결정 문구(영어)를 디스코드 화면용 한글로 되돌린다.

    decision_lifecycle.apply_label 이 만든 영어 문구를 화면에 보일 때 쓴다.
    """
    if not isinstance(value, str):
        return value
    v = value.strip()
    if v == "cancel":
        return "취소"
    if v == "hold (awaiting user decision)":
        return "보류(사용자 결정 대기)"
    if v.startswith("proceed with recommended:"):
        return "권장안으로 진행:" + value.split(":", 1)[1]
    if v == "proceed with recommended":
        return "권장안으로 진행"
    return value

