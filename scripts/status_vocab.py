#!/usr/bin/env python3
"""dispatched.jsonl status 어휘의 단일 출처(single source of truth).

`missing_result_scan.py`(결과 누락 적발)와 `chat_reaper.py`(채팅 정리)가
"이 작업이 끝났는가 / 결과가 있어야 하는가"를 **같은 기준**으로 판정하도록
어휘를 이 한 파일에 모은다. 한쪽만 고쳐져 서로 어긋나는 일을 막는다.

2026-12-06 오탐 사고: 콘솔이 쓰는 종료 표기(`answered-in-chat`,
`answered-in-console`, `answered-in-discord-thread`, `test-closed`)가
`missing_result_scan.py` 의 좁은 `CLOSED_STATUS` 에 없어서, 채팅에서 답하고
끝낸 정상 작업을 "결과 누락"으로 적발했다. 그래서 어휘를 넓히고 공유한다.

status 분류:
  · 종료(closed) — 결과 발행이 없어도 정상 종료로 본다(적발 대상 아님):
      closed, cancelled, canceled
      test-closed 등 `-closed` 로 끝나는 표기
      answered-in-chat, answered-in-console, answered-in-discord-thread 등
      `answered-in-` 로 시작하는 표기
  · 정상 완료(done) — `done` 은 **종료 어휘가 아니다**. 결과가
      `orchestration.results` 토픽에 있어야 정상이며, 결과가 없으면 결과 누락이다.
  · 그 밖(진행 중 등) — `none`/빈 값 등은 아직 끝나지 않은 작업으로 본다.

콘솔이 새 종료 표기를 쓰기 시작하면 **이 파일만** 갱신한다.
`docs/OPERATIONS.md` 의 「dispatched.jsonl status 어휘」 표 참고.
"""
from __future__ import annotations

# 정확히 일치하는 종료 표기
CLOSED_EXACT = frozenset({"closed", "cancelled", "canceled", "abandoned"})
# 접두 매칭 종료 표기: answered-in-chat / answered-in-console / answered-in-discord-thread …
# `answered-` 로 넓게 잡아 콘솔의 answered-* 표기를 모두 덮는다.
CLOSED_PREFIXES = ("answered-",)
# 접미 매칭 종료 표기: test-closed / -closed …
CLOSED_SUFFIXES = ("-closed",)

# '결과가 results 토픽에 있어야 하는' 정상 완료 표기. 종료 어휘가 아니다.
DONE_STATUS = "done"

# 배분 시점에 기록하는 기본 status. 종료 어휘가 아니므로 '활성'으로 판정된다.
# record_dispatch.py 가 모든 배분 레코드에 이 값을 남긴다(탐지가 살아있게 하려면 필수).
DISPATCHED_STATUS = "dispatched"


def normalize(status) -> str:
    """status 문자열을 비교용으로 정규화한다(None 안전, 소문자·공백 제거)."""
    return (status or "").strip().lower()


def is_closed_status(status) -> bool:
    """이 status 가 '종료'를 뜻하면 True.

    종료면 결과 발행이 없어도 정상으로 본다(적발 대상 아님).
    `done` 은 종료가 아니다 — 결과가 results 에 있어야 정상이다.
    """
    s = normalize(status)
    if not s:
        return False
    if s in CLOSED_EXACT:
        return True
    if any(s.startswith(p) for p in CLOSED_PREFIXES):
        return True
    if any(s.endswith(p) for p in CLOSED_SUFFIXES):
        return True
    return False


def is_done_status(status) -> bool:
    """결과가 results 토픽에 있어야 하는 정상 완료 표기인지."""
    return normalize(status) == DONE_STATUS


def closed_vocabulary() -> list[str]:
    """사람이 읽는 종료 어휘 목록(문서·테스트 참조용)."""
    out = sorted(CLOSED_EXACT)
    out += [p + "*" for p in CLOSED_PREFIXES]
    out += ["*" + sfx for sfx in CLOSED_SUFFIXES]
    return out
