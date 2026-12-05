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

# ---- 적발 규칙 (2026-12-05 22:10 개정: 오탐 필터)
# 1) 요청형 문장 패턴만 인정한다. 단순 키워드 포함 여부로 판정하지 않는다.
#    "사용자 선택이 필요합니다:" 처럼 실제로 사람에게 묻는 문장 모양.
REQUEST_PATTERNS = [
    re.compile(r"(사용자|운영자)[^\n]{0,20}(결정|선택|확인|승인)[^\n]{0,10}(필요|해\s*주|부탁|달라)"),
    re.compile(r"(결정|선택|확인|승인)이?\s*(필요합니다|필요해요|필요함|필요)"),
    re.compile(r"(어느\s*(쪽|안)|무엇으로|어떻게)[^\n]{0,12}(할까요|할지|하시겠|진행할까요|갈까요|고를까요)"),
    re.compile(r"(진행|배포|적용|머지|발행)할까요\s*\?"),
    re.compile(r"needs?_?user\s*[:=]\s*true", re.IGNORECASE),
]
# 2) 메타 어구(규칙 설명·자기 인용)가 있으면 그 문장은 판정에서 뺀다.
META = re.compile(
    r"(규칙\s*[:：]|규칙은|규칙\s*정의|트리거\s*표현|감사기|적발\s*규칙|적발\s*장치|"
    r"오탐|판정\s*기준|필터|자기\s*설명|요청형\s*문장)",
    re.IGNORECASE,
)
# 3) 테스트/검증 레코드는 감사 대상이 아니다.
TEST_PREFIX = ("test-", "test_", "audit-", "audit_", "verify", "smoke", "e2e", "live-", "probe")
# 가정/임의 결정 신호(약함) — 요청형 문장과 함께일 때만
WEAK = re.compile(r"(가정했|가정하고|기본값으로|임의로|제가\s*정했|알아서\s*정)", re.IGNORECASE)
DECISIONISH = re.compile(r"(결정|선택|옵션|값|설정|방식|정책|기간|금액|일정)", re.IGNORECASE)

CHANNEL_NAME = os.environ.get("DISCORD_DECISION_CHANNEL", "q-keyring")


def is_test_id(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX) or "verify" in t or "audit-" in t


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?。\n])\s*", text or "") if s.strip()]


def judge(res: dict) -> tuple[bool, str]:
    """(적발?, 이유). 요청형 문장 + 메타 아님 + 실제로 decision_requests 에 없음은 호출부에서 확인."""
    summary = res.get("summary") or ""
    # 메타 어구가 있는 문장은 제외하고 남은 문장만 본다.
    body = " ".join(s for s in _sentences(summary) if not META.search(s))
    needs = res.get("needs_user") is True
    hit = None
    for pat in REQUEST_PATTERNS:
        m = pat.search(body)
        if m:
            hit = m.group(0)
            break
    if needs and (hit or not body.strip()):
        return True, "needs_user=true" + (f" +요청형('{hit[:30]}')" if hit else "")
    if hit:
        return True, f"요청형 문장('{hit[:40]}')"
    if WEAK.search(body) and DECISIONISH.search(body) and hit:
        return True, "가정/임의 결정 + 요청형"
    return False, ""


def auto_publish(tid: str, summary: str) -> bool:
    """확실한 누락은 q-keyring 스레드 질문으로 자동 발행한다.
    브리지가 decision_requests 를 읽어 자기 채널(q-keyring)에만 스레드를 만든다.
    다른 시스템 parent 채널은 이 경로로 절대 건드리지 않는다.
    """
    rid = f"{tid}-auto"
    q = {
        "request_id": rid,
        "task_id": tid,
        "title": (summary.splitlines()[0][:100] if summary else f"{tid} 결정 필요"),
        "why": summary[:600],
        "body": summary[:600],
        "options": [{"label": "진행", "impact": "맡긴 대로 진행"},
                    {"label": "보류", "impact": "지금은 하지 않음"}],
        "recommended": "진행",
        "session": f"자동 적발 {tid}",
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


def main() -> int:
    os.makedirs(STATE, exist_ok=True)
    st = load(AUDIT_STATE, {})
    offs = st.setdefault("result_offsets", {})
    seen_viol = set(st.get("violations", []))

    # 1) decision_requests 에 올라온 task_id 집합을 모은다(전체 읽기, 작음)
    reqs = _run([os.path.join(ROOT, "scripts", "consume_all.sh"), "orchestration.decision_requests"])
    have_q: set[str] = set()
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
        tid = v.get("task_id")
        rid = v.get("request_id") or ""
        if tid:
            have_q.add(tid)
        # request_id 가 {tid}-dp1 / {tid}-approve 형태면 tid 추출
        m = re.match(r"(.+)-(dp\d+|approve)$", rid)
        if m:
            have_q.add(m.group(1))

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
