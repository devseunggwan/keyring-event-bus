#!/usr/bin/env python3
"""결과 답장 Embed 포맷 회귀 테스트 (순수 함수만, discord/broker 불필요).

다루는 결함:
  결과 답장이 평문 한 덩어리(헤더 + 내부 task_id + 파이프 나열 + 굵게 남발)라
  모바일에서 가독성이 나빴고, 1,700자에서 문장 중간이 뚝 끊겼다.

검증:
  A. 제목: 아이콘 + 요청 주제, task_id 노출 없음
  B. 색/아이콘: done/needs_user/failed
  C. 짧은 결과 → embed 1개 메시지 1개
  D. 4,096자 초과 → description 분할, 경계 절단(문장 중간 아님)
  E. 파이프 나열(2줄 이상) → 코드블록 고정폭, 한 줄짜리는 그대로
  F. needs_user → 노란색·경고 아이콘
  G. 빈 summary → 크래시 없음
  H. 총 6000자 한도 → 여러 메시지로 분할
  I. footer·timestamp 는 마지막 embed 에만
  J. 평문 폴백 문자열 유지
  K. 필드 분리(후속 작업 / 다음 행동)
"""
import importlib.util
import os
import sys
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# discord_bridge 는 게이트웨이용 websockets 를 최상단에서 import 한다 — 스텁으로 채운다.
try:  # pragma: no cover
    import websockets  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover
    _ws = types.ModuleType("websockets")
    _ws_asyncio = types.ModuleType("websockets.asyncio")
    _ws_client = types.ModuleType("websockets.asyncio.client")

    def _connect(*_a, **_k):
        raise RuntimeError("websockets stub")

    _ws_client.connect = _connect
    _ws_asyncio.client = _ws_client
    _ws.asyncio = _ws_asyncio
    sys.modules.setdefault("websockets", _ws)
    sys.modules.setdefault("websockets.asyncio", _ws_asyncio)
    sys.modules.setdefault("websockets.asyncio.client", _ws_client)

spec = importlib.util.spec_from_file_location("db", os.path.join(ROOT, "scripts", "discord_bridge.py"))
db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)

pass_n = fail_n = 0


def check(name, expected, actual):
    global pass_n, fail_n
    if expected == actual:
        print(f"PASS | {name}")
        pass_n += 1
    else:
        print(f"FAIL | {name} | expected={expected!r} actual={actual!r}")
        fail_n += 1


def ok(name, cond, detail=""):
    global pass_n, fail_n
    if cond:
        print(f"PASS | {name}")
        pass_n += 1
    else:
        print(f"FAIL | {name} | {detail}")
        fail_n += 1


# ---- A. 제목 ----
# 결과 제목은 '결과가 무엇인지'를 말한다. 요청 제목(사용자가 시킨 문장)은 제목이 아니라
# 본문 '요청' 필드로 내려 맥락만 남긴다(2026-12-11 실측 지적).
# 1) 결과 payload 의 title 이 있으면 그것을 쓴다.
check("A 결과 title 우선",
      "✅ 일반 요청 결과를 부모 채널로",
      db._result_embed_title("req-1579", "이거 고쳐줘", "무시", "done",
                             result_title="일반 요청 결과를 부모 채널로",
                             summary="다 고쳤습니다."))
# 2) 결과 title 이 없으면 summary 첫 줄(60자 이내)을 쓴다.
check("A summary 첫 줄을 제목으로",
      "✅ PR 28 리뷰 4건 대응 완료.",
      db._result_embed_title("req-1579", "이거 고쳐줘", "무시", "done",
                             result_title=None,
                             summary="PR #28 리뷰 4건 대응 완료.\n새 head 5caa170."))
# 3) 결과 title·summary 둘 다 없으면 task 제목.
check("A 결과·summary 없으면 task 제목",
      "✅ 디스코드 포맷 개선",
      db._result_embed_title("req-1579", "요청", "디스코드 포맷 개선", "done"))
# 4) 전부 없으면 폴백.
check("A 전부 없으면 폴백",
      "✅ 요청 처리 결과",
      db._result_embed_title("req-1579", None, None, "done"))
# 5) 요청 제목은 제목 후보에서 제외 — 결과 정보가 없고 요청만 있으면 폴백(요청 문장이 제목이 되지 않음).
check("A 요청 제목만 있으면 제목 아님(폴백)",
      "✅ 요청 처리 결과",
      db._result_embed_title("req-1579", "결과는 발행되었는데 나한테 디스코드로 보고는 안되었네", None, "done"))
# task_id 그 자체인 후보는 제목이 아니다
check("A 후보==tid → 폴백",
      "✅ 요청 처리 결과",
      db._result_embed_title("req-1579", "req-1579", "req-1579", "done"))
ok("A 제목에 task_id 미노출",
   "req-1579" not in db._result_embed_title("req-1579", "제목", None, "done"))
# summary 제목은 60자에서 잘린다.
long_sum = "가" * 200
_t = db._result_embed_title("req-x", None, None, "done", summary=long_sum)
ok("A summary 제목 60자 제한", len(_t) <= db.RESULT_TITLE_SUMMARY_LIMIT + 2, len(_t))

# ---- B. 색/아이콘 ----
check("B done 아이콘", "✅", db._status_icon(db._result_status_key("done")))
check("B failed 아이콘", "❌", db._status_icon(db._result_status_key("failed")))
check("B needs_user 상태키", "needs_user", db._result_status_key("done", needs_user=True))
check("B needs_user 아이콘", "⚠️", db._status_icon("needs_user"))
check("B done 색", 0x2ECC71, db._status_color("done"))
check("B needs_user 색", 0xF1C40F, db._status_color("needs_user"))
check("B failed 색", 0xE74C3C, db._status_color("failed"))

# ---- B2. 비문자열 status 도 예외 없이 알 수 없는 상태로 정규화한다(CodeRabbit #1) ----
ok("B2 숫자 status 예외 없음 → 기본 done", db._result_status_key(1) == "done", repr(db._result_status_key(1)))
ok("B2 None status 예외 없음 → 기본 done", db._result_status_key(None) == "done", repr(db._result_status_key(None)))
ok("B2 문자열 status 는 trim/lower 유지", db._result_status_key("  DONE ") == "done",
   repr(db._result_status_key("  DONE ")))

# ---- C. 짧은 결과 ----
msgs = db._build_result_embeds("done", False, "✅ 짧은 결과", "한 줄 요약입니다.")
check("C 메시지 1개", 1, len(msgs))
check("C embed 1개", 1, len(msgs[0]))
check("C 제목", "✅ 짧은 결과", msgs[0][0]["title"])
check("C 본문", "한 줄 요약입니다.", msgs[0][0]["description"])

# ---- D. 4,096자 초과 분할 + 경계 절단 ----
long_body = " ".join(f"문장{i}번째입니다." for i in range(600))
msgs = db._build_result_embeds("done", False, "✅ 긴 결과", long_body)
ok("D 여러 embed 로 분할", sum(len(m) for m in msgs) >= 2, len(msgs))
ok("D description 한도 이하",
   all(len(e["description"]) <= db.EMBED_DESC_LIMIT for m in msgs for e in m))
# 각 조각이 문장부호/줄바꿈/공백 경계에서 끝나야 한다(단어 중간 절단 금지)
for m in msgs:
    for e in m:
        d = e["description"]
        ok(f"D 경계 절단(끝={d[-6:]!r})",
           d.endswith((".", "!", "?", "```")) or d.endswith(" ") or "\n" in d[-3:],
           d[-10:])

# ---- E. 파이프 나열 ----
pipe_body = ("① 아임웹 DE | 이커머스 | 흑자 | 서울\n"
             "② 볼트테크 DE | 핀테크 | 흑자 | 서울\n"
             "③ 미리디 DE | 디자인 | 3~5년 | 서울")
formatted = db._format_summary(pipe_body)
ok("E 2줄 이상 파이프 → 코드블록", "```" in formatted and pipe_body.split("\n")[0] in formatted)
# 한 줄짜리 파이프는 그대로
one_line = "한 줄 | 파이프 | 유지"
check("E 한 줄 파이프 그대로", one_line, db._format_summary(one_line))
# 코드블록 안 파이프 줄은 다시 감싸지 않는다(울타리 중복 방지)
fenced = "```\na | b | c\nd | e | f\n```"
check("E 기존 코드블록 보존", fenced, db._format_summary(fenced))

# ---- F. needs_user ----
msgs = db._build_result_embeds("done", True, "⚠️ 확인 필요", "선택지를 골라 주세요.")
check("F needs_user 색", 0xF1C40F, msgs[0][0]["color"])
check("F needs_user 아이콘 제목", "⚠️ 확인 필요", msgs[0][0]["title"])

# ---- G. 빈 summary ----
msgs = db._build_result_embeds("done", False, "✅ 빈 결과", "")
ok("G 빈 summary 크래시 없음", len(msgs) == 1 and "description" in msgs[0][0])
msgs = db._build_result_embeds("", False, "📋 상태 없음", "")
ok("G 상태·본문 모두 빈 값", len(msgs) == 1)

# ---- H. 총 6000자 한도 → 여러 메시지 ----
huge = "가나다라마바사 " * 2000  # 약 1.4만 자
msgs = db._build_result_embeds("done", False, "✅ 거대 결과", huge)
ok("H 여러 메시지로 분할", len(msgs) >= 2, len(msgs))
for m in msgs:
    total = sum(len(e.get("title", "")) + len(e.get("description", ""))
                + sum(len(f.get("name", "")) + len(f.get("value", "")) for f in e.get("fields", []))
                + len((e.get("footer") or {}).get("text", ""))
                for e in m)
    ok(f"H 메시지당 6000자 이하({total})", total <= db.EMBED_TOTAL_LIMIT)

# ---- I. 분할된 모든 Discord 메시지에 footer, 마지막에만 timestamp ----
msgs = db._build_result_embeds("done", False, "✅ 결과", long_body)
ok("I 모든 메시지에 식별 footer", all(
   m[-1].get("footer", {}).get("text") == db.RESULT_FOOTER_TEXT for m in msgs))
ok("I timestamp 마지막 메시지에 있음", "timestamp" in msgs[-1][-1])
ok("I 앞 메시지에 timestamp 없음", all("timestamp" not in e for m in msgs[:-1] for e in m))

# ---- J. 평문 폴백 ----
fb = db._result_plaintext_fallback("req-1", "done", "요약", "req-1", False)
ok("J 폴백 헤더", fb.startswith("✅ **요청 처리 결과** (req-1)"))
ok("J 폴백 확인 안내", "확인" in fb)
fb2 = db._result_plaintext_fallback("req-1-fix", "failed", "실패", "req-1", True)
ok("J 폴백 후속 표기", "부모 요청: req-1" in fb2)

# ---- K. 필드 분리 ----
fields = db._build_result_fields({"next_action": "아임웹에 지원하기"}, {"title": "새 공고 발굴"}, True)
names = [f["name"] for f in fields]
ok("K 이어받은 작업 필드", "이어받은 작업" in names)
ok("K 다음 행동 필드", "다음 행동" in names)
msgs = db._build_result_embeds("done", False, "✅ 결과", "본문", fields)
ok("K 필드가 embed 에 실림", msgs[0][0].get("fields") == fields)
# 필드 value 한도
big_fields = db._build_result_fields({"next_action": "가" * 3000}, {}, False)
ok("K 필드 value 1024자 이하", len(big_fields[0]["value"]) <= db.EMBED_FIELD_VALUE_LIMIT)
# 회귀: next_action 이 dict 여도 .strip() 으로 결과 답장 전체가 죽지 않아야 한다(CodeRabbit ①).
dict_fields = db._build_result_fields(
    {"next_action": {"label": "검토", "url": "https://example.invalid"}}, {}, False)
ok("K next_action dict 안전 처리",
   dict_fields[0]["value"] == '{"label":"검토","url":"https://example.invalid"}')
ok("K next_action dict 도 1024자 이하",
   len(dict_fields[0]["value"]) <= db.EMBED_FIELD_VALUE_LIMIT)

# ---- L. 필드가 많아도 메시지당 6000자(CodeRabbit ⑤) ----
big_fields = [{"name": f"필드{i}", "value": "나" * 1000, "inline": False} for i in range(25)]
big_body = "가" * (db.EMBED_DESC_LIMIT * 3)
lmsgs = db._build_result_embeds("done", False, "✅ " + "제목" * 60, big_body, big_fields)
for m in lmsgs:
    total = sum(len(e.get("title", "")) + len(e.get("description", ""))
                + sum(len(f.get("name", "")) + len(f.get("value", ""))
                      for f in e.get("fields", []))
                + len((e.get("footer") or {}).get("text", "")) for e in m)
    ok(f"L 메시지당 6000자 이하({total})", total <= db.EMBED_TOTAL_LIMIT)
ok("L 필드 25개 전부 실림",
   sum(len(e.get("fields") or []) for m in lmsgs for e in m) == 25)
ok("L 각 메시지에 footer", all(m[-1].get("footer", {}).get("text") == db.RESULT_FOOTER_TEXT
                              for m in lmsgs))

# ---- M. 다음 행동이 1024자를 넘어도 끝을 버리지 않고 이어 필드로(CodeRabbit #1) ----
long_next = ("가" * 1024) + "; submit for approval"
mfields = db._build_result_fields({"next_action": long_next}, {}, False)
joined = "".join(f["value"] for f in mfields)
ok("M 긴 다음 행동 끝 보존", joined.endswith("submit for approval"), joined[-30:])
ok("M 모든 필드 1024자 이하", all(len(f["value"]) <= db.EMBED_FIELD_VALUE_LIMIT for f in mfields))
ok("M 이어 필드 이름", any(f["name"] == "다음 행동 (2)" for f in mfields))
short_fields = db._build_result_fields({"next_action": "짧은 행동"}, {}, False)
ok("M 짧은 행동은 한 필드", len(short_fields) == 1)

# ---- N. 코드펜스 안 ```example 꼬리 글은 닫는 울타리가 아니다(CodeRabbit #11) ----
fence_example = "```\ncode line\n```example\n| a | b |\n| c | d |"
fmt = db._format_summary(fence_example)
# 꼬리 글 울타리를 닫는 것으로 오판하지 않아, 내부 파이프 줄에 새 펜스를 끼워 넣지 않는다.
ok("N 꼬리 글 울타리 오판 없음(원문 보존)", fmt == fence_example, repr(fmt))

# ---- O. 코드펜스 상태가 청크마다 이월된다(CodeRabbit #6) ----
fence_body = "```\n" + ("x" * 9000) + "\n```"
chunks = db._split_text_on_boundary(fence_body, 200)
ok("O 청크 3개 이상", len(chunks) >= 3, len(chunks))
ok("O 첫 청크 닫는 울타리", chunks[0].rstrip().endswith("```"))
ok("O 둘째 청크 여는 울타리", chunks[1].lstrip().startswith("```"), repr(chunks[1][:10]))
# 모든 청크가 균형 잡힌 펜스를 가져야 한다(열고 닫음 짝수).
for ci, c in enumerate(chunks):
    ok(f"O 청크{ci} 펜스 짝수", c.count("```") % 2 == 0, c.count("```"))

# ---- P. 오버플로 트림이 글자를 잃거나 중복시키지 않는다(CodeRabbit #3) ----
trim_src = "```\n" + ("A" * 4088) + "ABCDWXYZ"
tchunks = db._split_text_on_boundary(trim_src, 4096)
ok("P 모든 청크 4096자 이하", all(len(c) <= 4096 for c in tchunks), [len(c) for c in tchunks])
# 원문 글자(A~Z, 개행 제외)가 순서대로 보존되어야 한다.
orig_body = trim_src.replace("```", "").replace("\n", "")
joined_body = "".join(c.replace("```", "").replace("\n", "") for c in tchunks)
ok("P 글자 보존(중복·유실 없음)", joined_body == orig_body,
   f"orig={len(orig_body)} got={len(joined_body)}")

# ---- Q. 인라인 백틱은 펜스로 오판하지 않는다(CodeRabbit #2, 줄 단위 카운트) ----
# 산문 속 ```(인라인)은 펜스가 아니다 → 열림으로 세지 않는다.
ok("Q 인라인 백틱 산문 → 펜스 열림 아님",
   db._fence_open_after("Use three backticks (```) in the example.", False) is False)
# 진짜 펜스 줄은 열림으로 센다.
ok("Q 진짜 펜스 줄 → 열림", db._fence_open_after("```", False) is True)
# 열린 상태에서 닫는 펜스 줄을 만나면 닫힌다.
ok("Q 열린 상태 + 닫는 펜스 줄 → 닫힘", db._fence_open_after("```", True) is False)
# 여러 줄: 열고 닫으면 최종 닫힘.
ok("Q 열고 닫은 여러 줄 → 닫힘", db._fence_open_after("```\ncode\n```", False) is False)
# 앞 공백 있는 펜스 줄도 펜스로 인정.
ok("Q 들여쓰기 펜스 줄 → 열림", db._fence_open_after("   ```", False) is True)

# ---- R. 코드블록이 열린 채 이어지면 다음 코드 줄 들여쓰기를 보존한다(CodeRabbit #3) ----
# 첫 청크를 채우는 긴 코드 줄 뒤에 4칸 들여쓰기 코드 줄이 온다. 재개한 청크에서 들여쓰기가 살아야.
r_src = "```\n" + ("x" * 250) + "\n    indented_code()\n```"
r_chunks = db._split_text_on_boundary(r_src, 200)
r_joined = "".join(r_chunks)
ok("R 들여쓰기 코드 줄 보존", "    indented_code()" in r_joined, repr(r_joined[-60:]))

# ---- S. detail 필드: summary 뒤에 이어 붙는다(#59, 하위호환) ----
s_none = db._build_result_embeds("done", False, "✅ 결과", "한 줄 요약.")
check("S detail 없음 → 본문=summary", "한 줄 요약.", s_none[0][0]["description"])
s_both = db._build_result_embeds("done", False, "✅ 결과", "한 줄 요약.", detail="상세 보고서 본문입니다.")
check("S detail 있음 → summary 뒤에 이어짐",
      "한 줄 요약.\n\n상세 보고서 본문입니다.", s_both[0][0]["description"])
ok("S detail 포함", "상세 보고서 본문입니다." in s_both[0][0]["description"])
s_only = db._build_result_embeds("done", False, "✅ 결과", "", detail="상세만 있음.")
check("S summary 빈 값 + detail → detail 그대로", "상세만 있음.", s_only[0][0]["description"])
big_detail = " ".join(f"항목{i}번째 줄입니다." for i in range(800))
s_big = db._build_result_embeds("done", False, "✅ 결과", "요약", detail=big_detail)
ok("S 긴 detail → 여러 embed", sum(len(m) for m in s_big) >= 2, len(s_big))
ok("S 긴 detail 모든 description 4096자 이하",
   all(len(e.get("description") or "") <= db.EMBED_DESC_LIMIT for m in s_big for e in m))
joined_desc = "".join(e.get("description") or "" for m in s_big for e in m)
ok("S 긴 detail 글자 보존(중복·유실 없음)",
   joined_desc.replace("\n", "").replace(" ", "").count("항목") == 800,
   joined_desc.count("항목"))
check("S _compose detail 없음 → summary", "요약", db._compose_result_body("요약", None))
check("S _compose 둘 다 → 개행 구분", "요약\n\n상세", db._compose_result_body("요약", "상세"))
check("S _compose 공백 detail → summary", "요약", db._compose_result_body("요약", "   "))
fb_detail = db._result_plaintext_fallback("req-1", "done", "요약", "req-1", False, detail="상세 본문")
ok("S 평문 폴백에 detail 포함", "상세 본문" in fb_detail, fb_detail[:120])

print(f"\n{pass_n} passed, {fail_n} failed")
sys.exit(1 if fail_n else 0)
