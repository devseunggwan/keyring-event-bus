#!/usr/bin/env python3
"""결정 질문 수명주기 판정 (순수 로직, I/O 없음).

브리지(`discord_bridge.py`)가 질문을 게시할 때 `deadline`·`if_no_decision` 을
맥락(context)에 저장하지만, 지금까지는 그것을 **렌더만** 하고 아무 동작도 하지
않았다. 승관님이 답을 놓치면 질문은 영원히 대기하고 미답 질문이 쌓인다.

이 모듈은 그 판정을 순수 함수로 떼어 낸다. 시간(`now`)과 질문 메타만 주면
"지금 무엇을 해야 하나"를 돌려준다. 디스코드 API 호출·상태 저장·토픽 발행은
브리지가 한다. 이렇게 나눠 두면 브로커나 디스코드 없이 회귀 테스트를 돌릴 수 있다.

규칙
- 마감 전: 아무것도 하지 않는다(none).
- 마감 후: 원 스레드에 재알림. 마감 직후 1회, 이후 REMINDER_INTERVAL_SECS 마다
  최대 MAX_REMINDERS 회.
- 재알림을 다 쓰고 마지막 재알림에서 REMINDER_INTERVAL_SECS 가 지나면 기본값
  (`if_no_decision`)을 적용한다. 단 **되돌리기 어려운 결정**(돈·계정·배포 등)은
  자동 적용하지 않고 hold 로만 둔다. 기본값이 없거나 해석 불가여도 hold.
- 스레드가 이미 삭제됐으면(thread_alive=False) 재알림하지 않고 expire.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

MAX_REMINDERS = 3
REMINDER_INTERVAL_SECS = 6 * 3600          # 재알림 간격 6시간
FINAL_GRACE_SECS = 6 * 3600                # 마지막 재알림 뒤 기본값 적용까지 유예

# if_no_decision 값 해석. 앞에 붙은 영문 토큰을 우선 본다.
_HOLD_RE = re.compile(r"\bhold\b|보류|그대로\s*두|유지", re.IGNORECASE)
_PROCEED_RE = re.compile(r"\bproceed\b|\bgo\b|진행|권장안|추천안|추천대로", re.IGNORECASE)
_ABORT_RE = re.compile(r"\babort\b|\bcancel\b|취소|중단|철회|하지\s*않", re.IGNORECASE)

# 되돌리기 어려운 결정 신호 — 이 말이 제목·배경·사실·선택지에 있으면 자동 적용 금지.
IRREVERSIBLE_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"결제", r"구매", r"주문", r"송금", r"이체", r"입금", r"출금", r"환불",
        r"계좌", r"카드", r"비밀번호", r"인증", r"로그인", r"탈퇴", r"해지",
        r"삭제", r"배포", r"deploy", r"머지", r"merge", r"\bpush\b", r"force",
        r"계정", r"권한", r"공개", r"게시", r"발행", r"계약", r"서명",
        r"삭제", r"파기", r"영구",
    )
]

_DATE_TIME_RE = re.compile(
    r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"          # 2026-12-09 / 2026.12.09
    r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?"      # 18:00[:00]
)
_MD_RE = re.compile(
    r"(\d{1,2})[/.](\d{1,2})"                        # 12/9, 12.9
    r"(?:\s*(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_KR_RE = re.compile(
    r"(\d{4})?년?\s*(\d{1,2})월\s*(\d{1,2})일"
    r"(?:\s*(\d{1,2})시(?:\s*(\d{1,2})분)?)?"
)


def _mk(y: int, mo: int, d: int, h: int = 23, mi: int = 59, s: int = 0):
    try:
        return int(datetime(y, mo, d, h, mi, s, tzinfo=KST).timestamp())
    except ValueError:
        return None


def parse_deadline(text, now: float | None = None) -> int | None:
    """마감 문자열을 KST epoch(초)로 바꾼다. 날짜만 있으면 그날 23:59.

    해석 실패면 None(마감 없음으로 본다 — 재알림·자동 적용 안 함).
    """
    if not text or not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    if now is None:
        now = datetime.now(KST).timestamp()
    now_dt = datetime.fromtimestamp(now, KST)

    m = _DATE_TIME_RE.search(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        h = int(m.group(4)) if m.group(4) else 23
        mi = int(m.group(5)) if m.group(5) else (59 if not m.group(4) else 0)
        sec = int(m.group(6)) if m.group(6) else 0
        return _mk(y, mo, d, h, mi, sec)

    m = _KR_RE.search(s)
    if m:
        y = int(m.group(1)) if m.group(1) else now_dt.year
        mo, d = int(m.group(2)), int(m.group(3))
        h = int(m.group(4)) if m.group(4) else 23
        mi = int(m.group(5)) if m.group(5) else (59 if not m.group(4) else 0)
        return _mk(y, mo, d, h, mi)

    m = _MD_RE.search(s)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        h = int(m.group(3)) if m.group(3) else 23
        mi = int(m.group(4)) if m.group(4) else (59 if not m.group(3) else 0)
        ts = _mk(now_dt.year, mo, d, h, mi)
        if ts is None:
            return None
        # 연말→연초 넘김: 30일 넘게 과거면 내년으로 본다.
        if ts < now - 30 * 86400:
            ts = _mk(now_dt.year + 1, mo, d, h, mi) or ts
        return ts
    return None


def classify_if_no_decision(text) -> str | None:
    """if_no_decision 문자열을 hold/proceed/abort 로 해석한다. 모르면 None."""
    if not text or not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    # 영문 토큰이 앞에 오는 관례를 먼저 본다.
    low = s.lower()
    if low.startswith("hold") or _HOLD_RE.search(s):
        return "hold"
    if low.startswith("proceed") or low.startswith("go") or _PROCEED_RE.search(s):
        return "proceed"
    if low.startswith("abort") or low.startswith("cancel") or _ABORT_RE.search(s):
        return "abort"
    return None


def is_irreversible(meta: dict) -> bool:
    """되돌리기 어려운 결정인가(돈·계정·배포·삭제 등). 자동 적용 금지 판단."""
    ctx = meta.get("context") or {}
    parts = [
        meta.get("title") or "",
        ctx.get("why") or "",
        ctx.get("goal") or "",
        ctx.get("body") or "",
    ]
    for f in (ctx.get("facts") or []):
        parts.append(str(f))
    for o in (ctx.get("options") or []):
        if isinstance(o, dict):
            parts.append(str(o.get("label") or ""))
            parts.append(str(o.get("impact") or ""))
    blob = "\n".join(parts)
    return any(p.search(blob) for p in IRREVERSIBLE_PATTERNS)


def lifecycle_of(meta: dict, now: float) -> dict:
    """질문 메타의 lifecycle 상태를 돌려준다(없으면 새로 만든 초기값)."""
    lc = meta.get("lifecycle")
    if not isinstance(lc, dict):
        lc = {}
    lc.setdefault("reminders_sent", 0)
    lc.setdefault("last_reminder_at", None)
    lc.setdefault("expired", False)
    lc.setdefault("auto_applied", False)
    lc.setdefault("finalized", False)
    return lc


def next_action(meta: dict, now: float, thread_alive: bool | None = None) -> dict:
    """지금 이 질문에 무엇을 해야 하는지 판정한다.

    반환
      {"action": "none"}
      {"action": "remind", "n": <1..3>}          # 재알림 n회차
      {"action": "finalize", "apply": "proceed"|"abort"|"hold", "auto": bool,
       "irreversible": bool}
      {"action": "expire"}                        # 스레드 삭제됨 → 404 회피
    """
    if meta.get("answered") or meta.get("cleaned"):
        return {"action": "none"}
    ctx = meta.get("context") or {}
    dl_ts = meta.get("deadline_ts")
    if dl_ts is None:
        dl_ts = parse_deadline(ctx.get("deadline"), now)
    if dl_ts is None:
        return {"action": "none"}                   # 마감 없음 → 수명주기 없음
    lc = lifecycle_of(meta, now)
    if lc.get("finalized"):
        return {"action": "none"}
    if now < int(dl_ts):
        return {"action": "none"}                   # 아직 마감 전
    # 마감 후 — 스레드가 죽었으면 재알림 없이 expire.
    if thread_alive is False:
        return {"action": "expire"}

    sent = int(lc.get("reminders_sent") or 0)
    last = lc.get("last_reminder_at")
    if sent < MAX_REMINDERS:
        if sent == 0:
            return {"action": "remind", "n": 1}
        if last is None or now - int(last) >= REMINDER_INTERVAL_SECS:
            return {"action": "remind", "n": sent + 1}
        return {"action": "none"}                   # 간격 대기
    # 재알림 소진 → 마지막 재알림에서 유예가 지나면 기본값 적용.
    if last is None or now - int(last) >= FINAL_GRACE_SECS:
        risky = is_irreversible(meta)
        want = classify_if_no_decision(ctx.get("if_no_decision"))
        if want in ("proceed", "abort") and not risky:
            return {"action": "finalize", "apply": want, "auto": True,
                    "irreversible": False}
        # 되돌리기 어려움 · 기본값 없음/해석 불가 → hold 로만.
        return {"action": "finalize", "apply": "hold",
                "auto": want in ("proceed", "abort"), "irreversible": risky}
    return {"action": "none"}                       # 마지막 재알림 뒤 유예 대기


def apply_label(applied: str, meta: dict) -> str:
    """자동 적용 시 decisions 토픽에 실을 결정 문구(영어 시스템 값).

    화면 표시는 브리지가 vocab.display_auto_decision() 으로 한글로 되돌린다.
    """
    ctx = meta.get("context") or {}
    if applied == "proceed":
        rec = ctx.get("recommended")
        return f"proceed with recommended: {rec}" if rec else "proceed with recommended"
    if applied == "abort":
        return "cancel"
    return "hold (awaiting user decision)"


def reminder_text(n: int) -> str:
    """원 스레드에 붙일 재알림 한 줄."""
    tail = "" if n < MAX_REMINDERS else f" (재알림 {n}/{MAX_REMINDERS}, 이 뒤로는 기본값이 적용됩니다)"
    return f"⏰ 아직 안 정하셨어요. 위 버튼으로 골라 주세요.{tail}"
