#!/usr/bin/env python3
"""질문 누락 적발(audit) — 작업 결과가 사용자 결정/확인을 요구하는데
decision_requests(디스코드 스레드)에 올라가지 않은 경우를 찾아 알린다.

적발 규칙:
  1) 결과에 needs_user:true 필드가 있는데 그 task_id 로 decision_requests 레코드가 없음
  2) 결과 summary 에 결정/확인 요구 표현(확인 필요·결정 대기·물어봐·사용자 결정·선택 필요·
     승인 필요·진행할까요·needs_user 등)이 있는데 decision_requests 레코드가 없음
  3) (약한 신호) summary 에 '가정했다/기본값으로/임의로' + 결정성 표현이 함께 있는데 레코드 없음

동작: results 토픽을 오프셋 포인터로 따라가 새 레코드만 검사한다(재시작 생존).
적발 항목은 state/missing_questions.jsonl 에 남기고, 표준출력에 ALERT 줄을 낸다(콘솔/훅이 집어감).
자동으로 질문을 발행하지 않는다 — 결과에는 선택지·본문이 없어 엉터리 질문이 되기 쉽다.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

def _bus_root() -> str:
    """Harness root: KEYRING_BUS_ROOT if set, else the checkout this file lives in."""
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
STATE = os.path.join(ROOT, "state")
AUDIT_STATE = os.path.join(STATE, "audit_missing.json")
VIOLATIONS = os.path.join(STATE, "missing_questions.jsonl")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")

# 버스 시스템 값(라벨·세션)은 영어 단일 출처(scripts/vocab.py)를 쓴다.
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import vocab  # noqa: E402

# ---- 적발 규칙 (2026-12-05 22:10 개정: 오탐 필터)
# 1) 요청형 문장 패턴만 인정한다. 단순 키워드 포함 여부로 판정하지 않는다.
#    문장마다 (a) 라벨/데이터플래그 제외 (b) 문장 종결 어미 요구 를 거친 뒤에만 매치한다.
#    (2026-12-07 개정: "※ 확인 필요:" 같은 리포트 데이터 라벨을 사용자 질문으로 오탐하던 문제)
REQUEST_PATTERNS = [
    # 사용자/운영자 + 결정어 + 필요/해주/부탁/달라 (사용자 주체가 분명한 요청)
    re.compile(r"(사용자|운영자)[^\n]{0,20}(결정|선택|확인|승인)[^\n]{0,10}(필요|해\s*주|부탁|달라)"),
    # 결정어 + '필요합니다/필요해요/필요함' — 종결 어미가 붙은 서술형 요청만. 맨 '필요'(라벨)는 제외.
    re.compile(r"(결정|선택|확인|승인)이?\s*(필요합니다|필요해요|필요함)"),
    # 선택지 질문
    re.compile(r"(어느\s*(쪽|안)|무엇으로|어떻게)[^\n]{0,12}(할까요|할지|하시겠|진행할까요|갈까요|고를까요)"),
    # 동작 + 할까요 / 할까요?
    re.compile(r"(진행|배포|적용|머지|발행|선택|결정|확인|승인)할까요"),
    re.compile(r"needs?_?user\s*[:=]\s*true", re.IGNORECASE),
]
# 2) 메타 어구(규칙 설명·자기 인용)가 있으면 그 문장은 판정에서 뺀다.
META = re.compile(
    r"(규칙\s*[:：]|규칙은|규칙\s*정의|트리거\s*표현|감사기|적발\s*규칙|적발\s*장치|"
    r"오탐|판정\s*기준|필터|자기\s*설명|요청형\s*문장)",
    re.IGNORECASE,
)
# 2-b) 데이터 품질 플래그 — 스크리너(screen_jobs.py)가 실제로 쓰는 어휘. 요청이 아니다.
#      붙여 쓴 복합어(단계확인필요·연차확인필요·연봉확인필요)는 어디에 나와도 제외.
DATA_FLAGS = re.compile(r"(단계확인필요|연차확인필요|연봉확인필요)", re.IGNORECASE)
# 2-c) 목록 마커로 시작하는 항목(※ - · * •)은 라벨/값 안내다.
LIST_MARKER = re.compile(r"^\s*[※\-·*•]\s*")
# 2-d) 요청형 문장 종결 어휘 — REQUEST_PATTERNS 의 필요합니다/필요해요/필요함 을 모두 포함해
#      judge()·is_definite_request() 가 같은 어휘를 쓰도록 단일 출처로 둔다(끝 마침표 허용).
_REQUEST_ENDINGS = (
    r"\?|。|습니다|합니다|해요|해\s*주세요|주세요|부탁드립니다|부탁드려요|"
    r"할까요|할지|하시겠|고를까요|갈까요|필요합니다|필요해요|필요함"
)
TERMINATION = re.compile(r"(" + _REQUEST_ENDINGS + r")[.!?。]*\s*$")
# 3) 테스트/검증 레코드는 감사 대상이 아니다.
TEST_PREFIX = ("test-", "test_", "audit-", "audit_", "verify", "smoke", "e2e", "live-", "probe")

CHANNEL_NAME = os.environ.get("DISCORD_DECISION_CHANNEL", "q-keyring")


def is_test_id(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX) or "verify" in t or "audit-" in t


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?。\n])\s*", text or "") if s.strip()]


def _is_data_label(sentence: str) -> bool:
    """리포트 라벨/데이터 품질 플래그 문장 — 사용자 질문이 아니다."""
    s = sentence.strip()
    if DATA_FLAGS.search(s):
        return True
    if LIST_MARKER.match(s):
        return True
    return False


def _match_request(sentence: str):
    """한 문장에서 요청형 매치를 찾는다. 매치 직후가 콜론이면 라벨이라 그 매치는 건너뛰고,
    같은 패턴의 다음 매치를 계속 본다(콜론 라벨 뒤에 진짜 요청이 이어질 수 있다)."""
    for pat in REQUEST_PATTERNS:
        for m in pat.finditer(sentence):
            tail = sentence[m.end():m.end() + 1]
            if tail in (":", "："):
                continue  # "확인 필요:" 같은 라벨 — 이 매치는 요청 아님, 다음 매치로
            return m.group(0)
    return None


def judge(res: dict) -> tuple[bool, str]:
    """(적발?, 이유). 요청형 문장 + 메타 아님 + 실제 게시 여부는 호출부에서 확인."""
    summary = res.get("summary") or ""
    if res.get("needs_user") is True:
        return True, "needs_user=true"
    for raw in _sentences(summary):
        s = raw.strip()
        if not s:
            continue
        if META.search(s):
            continue
        if _is_data_label(s):
            continue
        if not TERMINATION.search(s):
            continue  # 종결 어미·물음표 없는 문장은 라벨/구절 → 요청 아님
        hit = _match_request(s)
        if hit:
            return True, f"요청형 문장('{hit[:40]}')"
    return False, ""


def is_definite_request(summary: str) -> bool:
    """자동 발행 직전 좁은 재확인 — 사용자 결정을 확실히 요구하는 문장만 True.
    물음표로 끝나거나, 청유/서술 종결(해 주세요·부탁드립니다·필요합니다/필요해요/필요함·할까요)이
    있는 요청형 문장이 하나라도 있어야 한다. 라벨·데이터플래그는 통과 못 한다.
    종결 어휘는 TERMINATION 과 같은 단일 출처(_REQUEST_ENDINGS)를 쓴다."""
    strict = re.compile(r"(" + _REQUEST_ENDINGS + r")[.!?。]*\s*$")
    for raw in _sentences(summary):
        s = raw.strip()
        if not s or META.search(s) or _is_data_label(s):
            continue
        if not strict.search(s):
            continue
        if _match_request(s):
            return True
    return False


def should_publish(res: dict) -> bool:
    """자동 발행 직전 좁은 재확인 게이트. needs_user=true 는 명시적 플래그라 통과,
    그 밖에는 summary 가 확실한 요청형 문장이어야 발행한다(데이터 라벨 오탐 차단)."""
    if res.get("needs_user") is True:
        return True
    return is_definite_request(res.get("summary") or "")


def auto_publish(tid: str, summary: str) -> bool:
    """확실한 누락은 q-keyring 스레드 질문으로 자동 발행한다.
    브리지가 decision_requests 를 읽어 자기 채널(q-keyring)에만 스레드를 만든다.
    다른 시스템 parent 채널은 이 경로로 절대 건드리지 않는다.
    """
    rid = f"{tid}-auto"
    q = {
        "request_id": rid,
        "task_id": tid,
        "title": (summary.splitlines()[0][:100] if summary else vocab.TITLE_AUDIT_FALLBACK.format(tid=tid)),
        "why": summary[:600],
        "body": summary[:600],
        "options": [{"label": vocab.DECISION_APPROVE, "impact": vocab.NOTE_AUDIT_APPROVE},
                    {"label": vocab.DECISION_HOLD, "impact": vocab.NOTE_AUDIT_HOLD}],
        "recommended": vocab.DECISION_APPROVE,
        "session": f"{vocab.SESSION_PREFIX_AUDIT}{tid}",
        "source": "audit-auto",
    }
    r = subprocess.run(["rpk", "topic", "produce", "orchestration.decision_requests", "-f", "%v"],
                       input=json.dumps(q, ensure_ascii=False).encode(), capture_output=True,
                       env=dict(os.environ, RPK_BROKERS=BROKERS))
    ok = r.returncode == 0
    print(f"auto-publish {'ok' if ok else 'FAIL'} {rid}: {r.stdout.decode()[:80]}{r.stderr.decode()[:120]}",
          flush=True)
    return ok


def _run(cmd, inp=None):
    return subprocess.run(cmd, input=inp, capture_output=True,
                          env=dict(os.environ, RPK_BROKERS=BROKERS))


def _decode_stream(text: str) -> list[dict]:
    dec = json.JSONDecoder()
    out, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            break
        i = end
        if isinstance(obj, dict):
            out.append(obj)
    return out


def partition_hw(topic: str) -> dict[str, int]:
    p = _run(["rpk", "topic", "describe", topic, "--format", "json"])
    try:
        data = json.loads(p.stdout.decode() or "[]")
        return {str(x["partition"]): int(x["high_watermark"]) for x in data[0]["partitions"]}
    except Exception:
        return {}


def consume_new(topic: str, offsets: dict) -> list[dict]:
    hw = partition_hw(topic)
    out = []
    for part, high in hw.items():
        start = int(offsets.get(part, 0))
        if high <= start:
            continue
        take = min(high - start, 200)
        p = _run(["rpk", "topic", "consume", topic, "-p", part, "-o", str(start),
                  "-n", str(take), "--format", "json"])
        for rec in _decode_stream(p.stdout.decode() or ""):
            val = rec.get("value")
            rec["parsed"] = json.loads(val) if isinstance(val, str) else val
            out.append(rec)
    return out


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def note_request_id(have_q: set[str], tid: str, rid: str) -> None:
    """게시된 요청 하나를 have_q 에 반영한다. request_id 접미(-auto/-dpN/-approve)를
    원 task_id 로도 인식해, 자동 발행분이 '이미 게시됨'으로 정리되게 한다."""
    if tid:
        have_q.add(tid)
    m = re.match(r"(.+)-(auto|dp\d+|approve|approve\d+)$", rid or "")
    if m:
        have_q.add(m.group(1))


def bridge_question_task_ids(bridge: dict) -> set[str]:
    """discord_bridge.json 의 questions 키에서 원 task_id 집합을 뽑는다(자동 발행분 포함)."""
    have: set[str] = set()
    for rid in (bridge.get("questions") or {}).keys():
        note_request_id(have, "", rid)
    return have


def main() -> int:
    os.makedirs(STATE, exist_ok=True)
    st = load(AUDIT_STATE, {})
    offs = st.setdefault("result_offsets", {})
    seen_viol = set(st.get("violations", []))

    # 1) 이미 질문이 게시된 task_id 집합을 모은다. 두 곳을 모두 본다:
    #    (가) decision_requests 토픽  (나) state/discord_bridge.json 의 questions 키.
    #    request_id 에 -auto / -dp1 / -approve 접미가 붙어도 원 task_id 로 인식한다.
    have_q: set[str] = set()

    reqs = _run([os.path.join(ROOT, "scripts", "consume_all.sh"), "orchestration.decision_requests"])
    for line in (reqs.stdout.decode() or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            v = rec.get("value")
            v = json.loads(v) if isinstance(v, str) else v
        except Exception:
            continue
        if not v:
            continue
        note_request_id(have_q, v.get("task_id"), v.get("request_id") or "")

    # (나) 브리지 상태의 questions 키 — 자동 발행분은 여기에만 남는다.
    #     정본은 keyring.db 의 bridge_state(json), 없으면 legacy JSON 폴백.
    bridge = {}
    try:
        import sqlite3
        conn = sqlite3.connect(os.path.join(STATE, "keyring.db"))
        row = conn.execute("SELECT json FROM bridge_state WHERE name='bridge'").fetchone()
        conn.close()
        if row and row[0]:
            bridge = json.loads(row[0])
    except Exception:
        bridge = {}
    if not bridge:
        bridge = load(os.path.join(STATE, "discord_bridge.json"), {})
    have_q |= bridge_question_task_ids(bridge)

    # 2) 새 결과를 검사
    new_viol = 0
    for rec in consume_new("orchestration.results", offs):
        part = str(rec.get("partition"))
        nxt = int(rec.get("offset", 0)) + 1
        res = rec.get("parsed") or {}
        tid = res.get("task_id") or ""
        summary = (res.get("summary") or "")
        status = res.get("status") or ""
        key = f"{part}:{rec.get('offset')}"

        # 이미 알림된 offset 은 스킵(반복 알림 방지)
        if key in seen_viol:
            offs[part] = nxt
            continue
        # 수동 등록된 오탐 task 는 스킵
        if tid in set(st.get("false_positives_manual", [])):
            offs[part] = nxt
            continue
        # 테스트/검증 레코드는 감사 제외
        if not tid or is_test_id(tid):
            if tid and is_test_id(tid):
                st.setdefault("test_skipped", []).append({"task_id": tid, "key": key, "ts": int(time.time())})
                st["test_skipped"] = st["test_skipped"][-500:]
            offs[part] = nxt
            continue
        # 이미 decision_requests 에 올라갔으면 정상
        if tid in have_q:
            offs[part] = nxt
            continue

        suspected, reason = judge(res)
        if not suspected:
            # 오탐으로 판정 → 기록만 남기고 알림·발행 없음
            st.setdefault("false_positives", []).append(
                {"task_id": tid, "key": key, "reason": "no-request-pattern", "ts": int(time.time())})
            st["false_positives"] = st["false_positives"][-500:]
            offs[part] = nxt
            continue

        # 자동 발행 직전 좁은 재확인 — 데이터 라벨 오탐이면 발행하지 않고 오탐으로만 남긴다.
        # 단, needs_user=true 는 명시적 플래그라 문장 재확인 없이 통과시킨다(감사의 폴백 보존).
        if not should_publish(res):
            st.setdefault("false_positives", []).append(
                {"task_id": tid, "key": key, "reason": "not-definite-request", "ts": int(time.time())})
            st["false_positives"] = st["false_positives"][-500:]
            offs[part] = nxt
            continue

        # 확실한 누락 → 자동 스레드 발행(q-keyring 한정)
        published = auto_publish(tid, summary)
        vio = {
            "task_id": tid, "status": status, "reason": reason, "suspected": True,
            "auto_published": published, "summary": summary[:400],
            "partition": part, "offset": rec.get("offset"), "ts": int(time.time()),
        }
        with open(VIOLATIONS, "a") as f:
            f.write(json.dumps(vio, ensure_ascii=False) + "\n")
        seen_viol.add(key)
        new_viol += 1
        print(f"ALERT missing-question task={tid} reason={reason} auto={published} :: {summary[:120]}", flush=True)

        offs[part] = nxt

    st["result_offsets"] = offs
    st["violations"] = sorted(seen_viol)[-2000:]
    save(AUDIT_STATE, st)
    if new_viol == 0:
        print("audit: no new missing-question", flush=True)
    else:
        print(f"audit: {new_viol} new missing-question(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
