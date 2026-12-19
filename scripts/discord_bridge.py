#!/usr/bin/env python3
"""디스코드 결정 브리지 (Gateway + 버튼 상호작용).

- 채널: `q-keyring` 전용 텍스트 채널 하나 (없으면 만든다)
- 질문: 채널에 메시지 하나 + 선택지 버튼 + "직접 입력" 버튼
- 답: 버튼 클릭 또는 직접 입력 모달 → orchestration.decisions 로 전달
- 답이 끝나면 메시지에서 버튼을 떼고 고른 답을 보여 준 뒤 잠시 후 지운다

REST 는 curl(프록시 환경변수를 그대로 씀), 게이트웨이는 websockets(프록시 경유)를 쓴다.
토큰은 환경변수 DISCORD_BOT_TOKEN 으로만 받는다.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import traceback
import threading
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

from websockets.asyncio.client import connect

# 순수 판정 로직은 같은 폴더의 decision_lifecycle.py 에 있다(브로커·디스코드 없이 테스트 가능).
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location(
    "decision_lifecycle", str(Path(__file__).resolve().parent / "decision_lifecycle.py"))
dl = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(dl)

# 버스 시스템 값(영어) ↔ 화면 표시(한글) 매핑의 단일 출처.
_vspec = _ilu.spec_from_file_location(
    "vocab", str(Path(__file__).resolve().parent / "vocab.py"))
vocab = _ilu.module_from_spec(_vspec)
_vspec.loader.exec_module(vocab)

def _bus_root() -> str:
    """Harness root: KEYRING_BUS_ROOT if set, else the checkout this file lives in."""
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
STATE_PATH = os.path.join(ROOT, "state", "discord_bridge.json")
DB_PATH = os.path.join(ROOT, "state", "keyring.db")
OVERDUE_PATH = os.path.join(ROOT, "state", "decision_overdue.jsonl")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
REQ_TOPIC = "orchestration.decision_requests"
ANS_TOPIC = "orchestration.decisions"
API = "https://discord.com/api/v10"
TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
GUILD = os.environ.get("DISCORD_GUILD_ID", "")
USER_ID = os.environ.get("DISCORD_ASK_USER_ID", "").strip()
CHANNEL_NAME = os.environ.get("DISCORD_DECISION_CHANNEL", "q-keyring")
PROXY = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None
KST = timezone(timedelta(hours=9))
DELETE_AFTER_SECS = 90
THREAD_CLEANUP_SECS = 300   # 답 반영(또는 결과 답장) 후 스레드 정리까지 유예 (5분)
THREAD_ARCHIVE_DURATION = 10080  # 스레드 아카이브 유지(7일) — 삭제 대신 접기만
THREAD_RESULT_HOLD_MAX_SECS = 300    # 답한 뒤 5분 안에 정리한다(승관님 2026-12-12 지시).
                                     # 결과가 늦게 와도 스레드는 삭제가 아니라 아카이브라 다시 열어 답장한다.
CHANNEL_SWEEP_INTERVAL = 1800   # q-keyring 채널 주기 청소 간격 (30분)
CHANNEL_KEEP_SECS = 86400       # 봇 메시지 보존 기간 (24시간)
SWEEP_MAX_DELETE = 50           # 한 번 청소에서 지울 최대 개수 (레이트리밋 방지)
PARENT_SWEEP_MAX_PAGES = 10     # 부모 채널 복구 스캔 한 폴당 최대 페이지(레이트리밋 방지)
PARENT_SWEEP_PAGE_LIMIT = 20    # 부모 채널 복구 스캔 페이지당 메시지 수
PARENT_SWEEP_MAX_RETRY = 5       # 발행 실패 메시지 재시도 상한(영구 실패가 스캔을 막지 않게)

# ---- 결정 질문 맥락 라벨 (요청 본문에서 뽑아 v2 필드로 싣는다)
CONTEXT_LABELS = {
    "배경":       ("why",             None),   # 별칭: 왜·이유·background
    "사실":       ("facts",           "list"), # 별칭: 확인·확인된 사실·facts (여러 줄 누적)
    "선택지":     ("options",         "list"), # 별칭: 옵션·options
    "추천":       ("recommended",     "rec"),  # 별칭: recommend — "-" 뒤는 recommended_reason
    "마감":       ("deadline",        None),   # 별칭: 기한·deadline
    "안정하면":   ("if_no_decision",  None),   # 별칭: 미결정·if_none
    "링크":       ("link",            None),   # 별칭: link
    "원하는 것":  ("goal_prefix",     None),   # 별칭: 목표·goal
    "페르소나":   ("persona",         "persona"),  # 별칭: persona — 라이브러리 id 만 인정
}
CONTEXT_ALIASES = {
    "왜": "배경", "이유": "배경", "background": "배경",
    "확인": "사실", "확인된 사실": "사실", "facts": "사실",
    "옵션": "선택지", "options": "선택지",
    "recommend": "추천",
    "기한": "마감", "deadline": "마감",
    "미결정": "안정하면", "if_none": "안정하면",
    "link": "링크",
    "목표": "원하는 것", "goal": "원하는 것",
    "persona": "페르소나",
}


# ---------------------------------------------------------------- REST (curl)

def api(method: str, path: str, body: dict | None = None) -> tuple[int, dict | list | None]:
    cmd = ["curl", "-sS", "-m", "20", "-X", method, f"{API}{path}",
           "-H", f"Authorization: Bot {TOKEN}", "-H", "Content-Type: application/json",
           "-w", "\n%{http_code}"]
    if body is not None:
        cmd += ["-d", json.dumps(body, ensure_ascii=False)]
    p = subprocess.run(cmd, capture_output=True)
    out = p.stdout.decode() or ""
    if "\n" in out:
        payload, _, code = out.rpartition("\n")
    else:
        payload, code = out, "0"
    try:
        data = json.loads(payload) if payload.strip() else None
    except Exception:
        data = None
    return int(code or 0), data


def api_interaction(interaction_id: str, token: str, body: dict) -> tuple[int, dict | list | None]:
    cmd = ["curl", "-sS", "-m", "20", "-X", "POST",
           f"{API}/interactions/{interaction_id}/{token}/callback",
           "-H", "Content-Type: application/json",
           "-w", "\n%{http_code}", "-d", json.dumps(body, ensure_ascii=False)]
    p = subprocess.run(cmd, capture_output=True)
    out = p.stdout.decode() or ""
    payload, _, code = out.rpartition("\n") if "\n" in out else (out, "", "0")
    try:
        data = json.loads(payload) if payload.strip() else None
    except Exception:
        data = None
    return int(code or 0), data


# 429 레이트리밋 재시도: 한 번의 폴 루프 안에서 retry_after 만큼만 짧게 기다린다.
# 그보다 길면 재시도하지 않고 마지막 (429, body) 를 돌려줘 호출부가 '재시도 가능'으로 남긴다.
RATE_LIMIT_MAX_WAIT_SECS = 15.0


def _post_with_retry(path: str, body: dict) -> tuple[int, dict | list | None, bool]:
    """POST 한 번. 429 면 retry_after 만큼 기다려 재시도한다.

    반환: (code, data, rate_limited)
      rate_limited=True 는 '재시도해야 하지만 이번 폴에서 못 끝냄'을 뜻한다
      (retry_after 가 너무 길어 다음 폴로 미뤄야 하는 경우).
    """
    code, data = api("POST", path, body)
    if code != 429:
        return code, data, False
    # retry_after 는 초 단위 실수일 수 있다(Discord).
    wait = 1.0
    try:
        ra = (data or {}).get("retry_after") if isinstance(data, dict) else None
        if ra is not None:
            wait = float(ra)
    except (TypeError, ValueError):
        wait = 1.0
    if wait > RATE_LIMIT_MAX_WAIT_SECS:
        return code, data, True
    time.sleep(max(0.0, wait))
    code, data = api("POST", path, body)
    return code, data, (code == 429)


# ---------------------------------------------------------------- state

def load_state() -> dict:
    """브리지 상태를 읽는다.

    정본은 keyring.db 의 bridge_state 한 행(원자 저장). DB 에 아직 없으면(첫 실행/마이그
    전) legacy discord_bridge.json 에서 읽어 초기값으로 쓴다 — 이때는 저장 전까지 파일은
    건드리지 않는다(save_state 가 DB 로만 쓴다).
    """
    import state_db
    s = None
    try:
        conn = state_db.init_db(path=DB_PATH)
        try:
            s = state_db.load_bridge_state(conn)
        finally:
            conn.close()
    except Exception:
        s = None
    if s is None:
        try:
            with open(STATE_PATH) as f:
                s = json.load(f)
        except Exception:
            s = {}
    s.setdefault("seq", 0)
    s.setdefault("questions", {})
    s.setdefault("channel_id", None)
    s.setdefault("seen_messages", [])
    s.setdefault("requests", {})
    s.setdefault("result_offsets", {})
    s.setdefault("result_threads", {})
    s.setdefault("orphan_threads", {})
    s.setdefault("thread_parents", {})
    return s


STATE_LOCK = threading.RLock()
# 결과 착지 원장(DB). main 에서 _init_result_ledger() 로 켠다. None 이면 기존 동작(테스트).
# 승관님 2026-12-12: "④ 착지 — DB INSERT 성공해야만 오프셋 전진". 전달 실패해도 DB 에 남겨
# 재시도·재생할 수 있게 한다(토픽 24h 만료와 무관).
RESULT_LEDGER = None
RESULT_LEDGER_CONSUMER = "bridge"
RESULT_TOPIC = "orchestration.results"


def _init_result_ledger():
    """main 전용: DB 를 열어 results 착지 원장으로 쓰고, 소비자 오프셋도 DB 로 이관한다."""
    global RESULT_LEDGER
    import state_db
    try:
        RESULT_LEDGER = state_db.init_db(path=DB_PATH)
    except Exception:
        RESULT_LEDGER = None
        traceback.print_exc()


def _adopt_consumer_offsets(state: dict) -> None:
    """소비자 오프셋을 DB(consumer_offsets)와 JSON(state.result_offsets) 중 **큰 값**으로
    맞춘다. 최초 전환 시 두 곳이 어긋나 있어도 이미 처리한 결과를 다시 보내지 않게 한다.

    앞으로 save_state 는 DB consumer_offsets 에도 쓴다(아래 _mirror_offsets).
    """
    if RESULT_LEDGER is None:
        return
    import state_db
    try:
        db_offs = state_db.load_consumer_offsets(RESULT_LEDGER, RESULT_LEDGER_CONSUMER, RESULT_TOPIC)
    except Exception:
        traceback.print_exc()
        return
    offs = state.setdefault("result_offsets", {})
    merged = dict(db_offs)
    for part, val in offs.items():
        try:
            merged[part] = max(int(merged.get(part, 0)), int(val))
        except (TypeError, ValueError):
            merged[part] = int(merged.get(part, 0))
    # JSON 과 DB 를 큰 값으로 통일
    for part, val in merged.items():
        offs[part] = val
        try:
            state_db.set_consumer_offset(RESULT_LEDGER, RESULT_LEDGER_CONSUMER, RESULT_TOPIC, part, val)
        except Exception:
            traceback.print_exc()


def _mirror_offsets(state: dict) -> None:
    """save_state 직후: 결과 소비자 오프셋을 DB consumer_offsets 에도 반영한다."""
    if RESULT_LEDGER is None:
        return
    import state_db
    for part, val in (state.get("result_offsets") or {}).items():
        try:
            state_db.set_consumer_offset(RESULT_LEDGER, RESULT_LEDGER_CONSUMER, RESULT_TOPIC,
                                         part, int(val))
        except Exception:
            traceback.print_exc()


def _ledger_land(part: str, offset: int, tid: str, status: str | None, summary: str | None,
                 detail: str | None = None) -> bool:
    """results 원장에 (partition,offset) 로 1줄 INSERT. 성공(신규 or 이미있음)=True.

    False 는 DB 오류다 — 이 경우 오프셋을 전진시키지 않고 다음 폴에서 재시도한다.
    (partition,offset) PK 라 재시도 시 중복 행이 생기지 않는다(멱등 착지점).
    """
    if RESULT_LEDGER is None:
        return True  # 원장 비활성(테스트): 기존 동작 유지
    import state_db
    try:
        state_db.add_result(RESULT_LEDGER, tid, str(part), int(offset),
                            status=status, summary=summary, detail=detail,
                            received_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        return True
    except Exception as e:  # noqa: BLE001
        print(f"ledger INSERT failed {tid} p{part}o{offset}: {e!r}", flush=True)
        return False


def _ledger_mark_delivered(part: str, offset: int, channel: str | None, message_id: str | None) -> None:
    if RESULT_LEDGER is None:
        return
    import state_db
    try:
        state_db.mark_result_delivered(RESULT_LEDGER, str(part), int(offset), channel, message_id)
    except Exception:
        traceback.print_exc()


def _ledger_attempt(part: str, offset: int, error: str | None = None) -> None:
    if RESULT_LEDGER is None:
        return
    import state_db
    try:
        state_db.record_result_attempt(RESULT_LEDGER, str(part), int(offset), error)
    except Exception:
        pass
LOG_PATH = os.path.join(ROOT, "logs", "discord_bridge.log")
LOG_MAX_BYTES = 5 * 1024 * 1024


def rotate_log() -> None:
    """브리지 로그가 5MB 를 넘으면 한 번만 .1 로 밀고 새로 쓴다."""
    try:
        if os.path.getsize(LOG_PATH) < LOG_MAX_BYTES:
            return
        os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "w") as f:
            f.write("")
    except Exception:
        pass


def save_state(s: dict) -> None:
    """브리지 상태를 DB 의 bridge_state 한 행에 원자 저장한다.

    186KB JSON 을 매번 통째로 덮어쓰던 것을 단일 트랜잭션 upsert 로 바꾼다. 저장이
    실패하면 예외를 올려 호출부가 알 수 있게 한다(조용한 유실 방지).
    """
    import state_db
    with STATE_LOCK:
        conn = state_db.init_db(path=DB_PATH)
        try:
            state_db.save_bridge_state(conn, s)
        finally:
            conn.close()
    _mirror_offsets(s)


# ---------------------------------------------------------------- kafka

def produce(topic: str, payload: dict) -> bool:
    """토픽에 발행한다. rpk 가 비정상 종료하면 False 를 돌려준다(#10).

    호출부(_ingest_thread 등)가 발행 성공 여부를 확인한 뒤에야 메시지 id 를 seen 으로
    기록하고 접수 회신을 보낼 수 있게 한다 — 발행 실패를 성공으로 기록해 복구가
    그 후속 글을 영영 건너뛰는 일을 막는다. 반환값을 무시하는 다른 호출부는 기존과
    동작이 같다(예전엔 실패를 조용히 삼켰다).
    """
    p = subprocess.run(["rpk", "topic", "produce", topic, "-f", "%v"],
                       input=json.dumps(payload, ensure_ascii=False).encode(),
                       env=dict(os.environ, RPK_BROKERS=BROKERS), check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if p.returncode != 0:
        err = (p.stderr or b"").decode(errors="replace")[:300]
        print(f"produce failed topic={topic} rc={p.returncode}: {err}", flush=True)
        return False
    return True


def consume(topic: str) -> list[dict]:
    """consume_all.sh 로 high_watermark 만큼만 읽어 즉시 끝낸다."""
    helper = os.path.join(ROOT, "scripts", "consume_all.sh")
    p = subprocess.run([helper, topic], capture_output=True,
                       env=dict(os.environ, RPK_BROKERS=BROKERS))
    out = []
    for line in (p.stdout.decode() or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            val = rec.get("value")
            rec["parsed"] = json.loads(val) if isinstance(val, str) else val
            out.append(rec)
        except Exception:
            continue
    return out


def _decode_stream(text: str) -> list[dict]:
    """rpk 는 pretty JSON 을 여러 줄로 이어 붙여 낸다. 연속 JSON 객체를 차례로 파싱한다."""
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
    """{partition: high_watermark}. 실패하면 빈 dict."""
    p = subprocess.run(["rpk", "topic", "describe", topic, "--format", "json"],
                       capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS),
                       timeout=20)
    try:
        data = json.loads(p.stdout.decode() or "[]")
        return {str(x["partition"]): int(x["high_watermark"]) for x in data[0]["partitions"]}
    except Exception:
        return {}


def parse_res_cid(cid: str) -> tuple[str, int] | None:
    """결과 확인 버튼 custom_id `res:<partition>:<offset>` 을 (partition, offset) 으로 푼다.
    형식이 다르면 None. 버튼 custom_id 는 task_id 없이 (partition, offset) 만 담는다(#5)."""
    if not isinstance(cid, str) or not cid.startswith("res:"):
        return None
    parts = cid.split(":")
    if len(parts) != 3:
        return None
    _, part, off = parts
    try:
        return part, int(off)
    except ValueError:
        return None


def consume_new(topic: str, offsets: dict) -> list[dict]:
    """offsets({partition: next_offset}) 이후의 레코드만 읽는다. 끝나지 않는 consume 을 피한다.
    오프셋은 건드리지 않는다(호출한 쪽이 처리 성공 뒤 advance 한다)."""
    hw = partition_hw(topic)
    if not hw:
        return []
    out = []
    for part, high in hw.items():
        start = int(offsets.get(part, 0))
        if high <= start:
            continue
        take = min(high - start, 100)
        cmd = ["rpk", "topic", "consume", topic, "-p", part, "-o", str(start),
               "-n", str(take), "--format", "json"]
        p = subprocess.run(cmd, capture_output=True,
                           env=dict(os.environ, RPK_BROKERS=BROKERS), timeout=20)
        for rec in _decode_stream(p.stdout.decode() or ""):
            val = rec.get("value")
            # 비-JSON 레코드 하나가 consume 전체를 막지 않게 한다(2026-12-07 사고 근본 수정).
            # 파싱 실패 시 parsed=None 으로 두고 **레코드는 그대로 돌려준다** — 호출한 쪽이
            # 오프셋을 전진시켜 브리지가 멈추지 않게 한다(다음 레코드부터 계속 처리).
            if isinstance(val, str):
                try:
                    rec["parsed"] = json.loads(val)
                except (ValueError, TypeError):
                    rec["parsed"] = None
                    rec["_bad_json"] = True
                    print(f"skip non-JSON record {topic} p{part} "
                          f"offset={rec.get('offset')} value={val[:60]!r}", flush=True)
            else:
                rec["parsed"] = val
            out.append(rec)
    return out


# ---------------------------------------------------------------- channel

def ensure_channel(state: dict) -> str | None:
    cid = state.get("channel_id")
    if cid:
        code, ch = api("GET", f"/channels/{cid}")
        if code == 200 and isinstance(ch, dict):
            return cid
        state["channel_id"] = None

    code, chans = api("GET", f"/guilds/{GUILD}/channels")
    if code != 200 or not isinstance(chans, list):
        return None
    for c in chans:
        if c.get("type") == 0 and c.get("name") == CHANNEL_NAME:
            state["channel_id"] = c["id"]
            save_state(state)
            return c["id"]

    code, ch = api("POST", f"/guilds/{GUILD}/channels",
                   {"name": CHANNEL_NAME, "type": 0,
                    "topic": "키링 결정 질문 (버튼으로 답)"})
    if code in (200, 201) and isinstance(ch, dict):
        state["channel_id"] = ch["id"]
        save_state(state)
        return ch["id"]
    print(f"channel create failed {code} {ch}", flush=True)
    return None


# ---------------------------------------------------------------- rendering

def option_labels(opts: list) -> list[str]:
    """디스코드 버튼·본문에 보일 **표시용** 라벨(한글). payload 의 영어 code 를 한글로 되돌린다."""
    out = []
    for o in opts:
        if isinstance(o, dict):
            label = vocab.display_label(o.get("label") or "")
            note = vocab.display_note(o.get("note"))
            out.append(f"{label}" + (f": {note}" if note else ""))
        else:
            out.append(str(o))
    return out


def option_codes(opts: list) -> list[str]:
    """payload 그대로의 라벨(버스에 실을 값, 영어 code). 버튼 답을 decisions 토픽에 실을 때 쓴다."""
    out = []
    for o in opts:
        if isinstance(o, dict):
            out.append((o.get("label") or "").strip())
        else:
            out.append(str(o))
    return out


def option_lines(opts: list) -> list[str]:
    """텍스트 본문용: '라벨 — impact' (버튼 라벨은 option_labels 를 그대로 쓴다)."""
    out = []
    for o in opts:
        if isinstance(o, dict):
            lab = vocab.display_label((o.get("label") or "").strip())
            imp = vocab.display_note(o.get("impact") or o.get("note"))
            out.append(f"{lab} — {imp}" if imp else lab)
        else:
            out.append(str(o))
    return out


_PERSONA_IDS_CACHE: set[str] | None = None


def _persona_ids() -> set[str]:
    """conf/personas.json 의 persona id 집합(없거나 깨지면 빈 집합). 한 번만 읽는다."""
    global _PERSONA_IDS_CACHE
    if _PERSONA_IDS_CACHE is not None:
        return _PERSONA_IDS_CACHE
    ids: set[str] = set()
    try:
        with open(os.path.join(ROOT, "conf", "personas.json"), encoding="utf-8") as f:
            data = json.load(f)
        personas = data.get("personas") if isinstance(data, dict) else None
        if isinstance(personas, dict):
            ids = {str(k) for k in personas.keys()}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        ids = set()
    _PERSONA_IDS_CACHE = ids
    return ids


def parse_context(text: str) -> tuple[str, dict]:
    """첫 줄=제목, 라벨 줄=컨텍스트, 나머지=goal. 라벨이 없으면 ({}, text) 그대로.
    확정 라벨(CONTEXT_LABELS/ALIASES)만 인식하고, 모르는 라벨 줄은 goal 에 보존한다.
    """
    lines = (text or "").splitlines()
    if not lines:
        return "", {}
    title = lines[0].strip()
    ctx: dict = {}
    goal_lines: list[str] = []
    goal_prefix: list[str] = []
    facts: list[str] = []
    opts: list[str] = []
    for raw in lines[1:]:
        line = raw.strip()
        if not line:
            continue
        if ":" in line or "：" in line:
            head, sep, rest = line.replace("：", ":", 1).partition(":")
            key = head.strip().lower()
            key = CONTEXT_ALIASES.get(key, head.strip())
            dest = CONTEXT_LABELS.get(key)
            rest = rest.strip()
            if dest:
                field, kind = dest
                if kind == "list":
                    if field == "facts":
                        facts.append(rest)
                    elif field == "options":
                        # "A / B / C" 또는 "- A: 영향" 지원
                        for part in re.split(r"\s*/\s*", rest) if " / " in rest else [rest]:
                            part = part.strip().lstrip("-•").strip()
                            if part:
                                opts.append(part)
                elif kind == "rec":
                    if "-" in rest:
                        rec, reason = rest.split("-", 1)
                        ctx["recommended"] = rec.strip()
                        ctx["recommended_reason"] = reason.strip()
                    else:
                        ctx["recommended"] = rest
                elif field == "goal_prefix":
                    goal_prefix.append(rest)
                elif kind == "persona":
                    # 닫힌 어휘: 라이브러리(conf/personas.json)의 id 만 인정한다.
                    # 모르는 값은 버리고 경고만 남긴다(자유 텍스트를 브리프로 승격하지 않음).
                    pid = rest.split()[0].strip() if rest.strip() else ""
                    allowed = _persona_ids()
                    if pid and pid in allowed:
                        ctx["persona"] = pid
                    else:
                        # 거부 표식을 남긴다 — 렌더 단계가 레인 기본값으로 폴백하지 않게.
                        ctx["persona_rejected"] = True
                        print(f"warn: 알 수 없는 persona 라벨 값 '{rest[:60]}' 무시"
                              f"(허용: {', '.join(sorted(allowed)) or '없음'})", flush=True)
                else:
                    ctx[field] = rest
                continue
        # 모르는 라벨·라벨 없는 줄은 goal 로 보존
        goal_lines.append(line)
    if facts:
        ctx["facts"] = facts
    if opts:
        ctx["options"] = [{"label": o.split(":", 1)[0].strip(),
                           "impact": o.split(":", 1)[1].strip()} if ":" in o else {"label": o}
                          for o in opts]
    # [2026-12-05 22:20 「지금 수정」 확정] 원하는 것(goal_prefix) 값이 버려지지 않게 ctx 로 노출.
    # 원하는 것이 있으면 그것을, 없으면 나머지 goal 텍스트를 ctx["goal"] 로 남긴다.
    if goal_prefix:
        ctx["goal"] = "\n".join(goal_prefix).strip()
    elif goal_lines:
        ctx["goal"] = "\n".join(goal_lines).strip()
    return title, ctx


def build_message(req: dict, num: int) -> tuple[str, list, str]:
    """v2 렌더: 섹션 + 예산 배분 + 우선순위 절단. 옛 페이로드(body 만 있는 것)도 그대로 렌더."""
    TOTAL = 1900

    def _s(v, n):
        v = (v or "").strip()
        return v if len(v) <= n else v[:n - 1] + "…"

    title = _s(vocab.display_title(req.get("title")) or "결정 질문", 160)
    opts = req.get("options") or []
    labels = option_labels(opts)
    rec = vocab.display_label(req.get("recommended"))

    lines = [f"<@{USER_ID}> 질문 #{num}", f"**{title}**", ""]
    used = len("\n".join(lines))

    def add(block, budget):
        nonlocal used
        b = _s(block, min(budget, max(0, TOTAL - used - 120)))  # 세션+안내 120자 예약
        if b:
            lines.append(b)
            lines.append("")
            used = len("\n".join(lines))

    # v2 필드가 있으면 섹션 렌더, 없으면 옛 방식(body)
    body = (req.get("body") or "").strip()
    if req.get("goal"):
        add(f"**원하는 것**\n{req['goal']}", 300)
    if req.get("why"):
        add(f"**왜 정해야 하나**\n{req['why']}", 400)
    elif body:
        add(body, 400)
    facts = req.get("facts") or []
    if facts:
        add("**확인된 사실**\n" + "\n".join(f"• {f}" for f in facts[:8]), 320)
    if labels:
        ol = option_lines(opts)
        extra = "" if len(ol) <= 9 else "\n(10번째부터는 버튼 없음, 직접 입력)"
        add("**선택지**\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(ol, 1)) + extra, 400)
    if rec:
        blk = f"**추천: {rec}**"
        if req.get("recommended_reason"):
            blk += f"\n{req['recommended_reason']}"
        add(blk, 240)
    if req.get("if_no_decision"):
        blk = f"**안 정하면**\n{req['if_no_decision']}"
        if req.get("deadline"):
            blk += f"\n⏰ 마감: {req['deadline']}"
        add(blk, 140)
    elif req.get("deadline"):
        add(f"⏰ 마감: {req['deadline']}", 60)
    link = req.get("link")
    if link:
        add(f"참고 링크: {link}", 120)
    # 절대 자르지 않는 꼬리
    sess = _s(vocab.display_session(req.get("session")) or req.get("task_id") or "키링 오케스트레이터", 80)
    lines.append(f"묻는 세션: {sess}")
    lines.append("아래 버튼으로 고르거나 **직접 입력**을 눌러 답해 주세요.")
    content = "\n".join(lines)[:TOTAL]

    rid = req["_rid"]
    rows = []
    row: list = []
    for i, label in enumerate(labels[:9]):
        row.append({"type": 2, "style": 2,
                    "label": label[:80] or f"선택지 {i+1}",
                    "custom_id": f"kr:ans:{rid}:{i}"})
        if len(row) == 5:
            rows.append({"type": 1, "components": row})
            row = []
    row.append({"type": 2, "style": 1, "label": "직접 입력",
                "custom_id": f"kr:free:{rid}"})
    rows.append({"type": 1, "components": row})
    thread_name = f"Q{num} {title}"[:100]
    return content, rows[:5], thread_name


def answered_content(meta: dict, decision: str) -> str:
    head = f"✅ **{vocab.display_title(meta.get('title'))}** (질문 #{meta.get('num')})"
    shown = vocab.display_label(vocab.display_auto_decision(decision))
    return f"{head}\n답: **{shown[:1500]}**\n전달했습니다. 이 메시지는 곧 사라집니다."


# ---------------------------------------------------------------- posting

def post_pending_sync(state: dict) -> None:
    """decision_requests 토픽을 오프셋 포인터로 따라가며 아직 안 올린 질문만 게시한다."""
    offs = state.setdefault("req_offsets", {})
    for rec in consume_new(REQ_TOPIC, offs):
        req = rec.get("parsed") or {}
        part = str(rec.get("partition"))
        nxt = int(rec.get("offset", 0)) + 1
        rid = str(req.get("request_id") or f"{rec.get('partition')}:{rec.get('offset')}")
        qs = state["questions"]
        if rid in qs:
            if int(offs.get(part, 0)) < nxt:
                offs[part] = nxt
                save_state(state)
            continue
        ch = ensure_channel(state)
        if not ch:
            print("no channel", flush=True)
            return
        req["_rid"] = rid
        # (D) 필수 필드 누락 시 거부 없이 경고 로그만 남기고 게시한다.
        miss = []
        if not req.get("why") and not req.get("body"):
            miss.append("why/body")
        opts_ = req.get("options") or []
        if any(isinstance(o, dict) and not o.get("impact") and not o.get("note") for o in opts_):
            miss.append("options[].impact")
        if miss:
            print(f"warn {rid}: 필수 맥락 누락 {miss} (게시는 진행)", flush=True)
        state["seq"] = int(state.get("seq", 0)) + 1
        num = 100000 + state["seq"]
        content, rows, thread_name = build_message(req, num)
        # 1) q-keyring 채널에 공개 스레드 생성 (앵커 메시지 없이, type 11 = PUBLIC_THREAD)
        tcode, th = api("POST", f"/channels/{ch}/threads",
                        {"name": thread_name, "type": 11,
                         "auto_archive_duration": 10080})
        if tcode not in (200, 201) or not isinstance(th, dict):
            print(f"thread create failed {tcode} {th}", flush=True)
            state["seq"] -= 1
            return  # 오프셋 미전진 → 다음 폴에서 재시도
        thread_id = th["id"]
        # 2) 스레드 안에 폼 + 버튼 게시
        code, msg = api("POST", f"/channels/{thread_id}/messages",
                        {"content": content, "components": rows,
                         "allowed_mentions": {"users": [USER_ID]}})
        if code not in (200, 201) or not isinstance(msg, dict):
            print(f"post failed {code} {msg}", flush=True)
            api("DELETE", f"/channels/{thread_id}")  # 빈 스레드 정리
            state["seq"] -= 1
            return  # 오프셋을 올리지 않는다. 다음 폴에서 다시 시도
        qs[rid] = {
            "message_id": msg["id"], "channel_id": thread_id,
            "thread_id": thread_id, "parent_id": ch, "num": num,
            "title": req.get("title"), "options": req.get("options") or [],
            "recommended": req.get("recommended"),
            "task_id": req.get("task_id") or rid,
            # (B) 답 뒤 스냅샷의 유일한 출처: 게시 시점의 v2 필드 전체를 저장.
            "context": {k: req.get(k) for k in (
                "why", "facts", "options", "recommended", "recommended_reason",
                "if_no_decision", "deadline", "link", "body", "goal") if req.get(k)},
            "answered": False, "cleaned": False,
            "created_at": int(time.time()),
            # 마감 수명주기: 게시 시점에 마감을 epoch 로 고정해 두고, 재알림 횟수를
            # lifecycle 에 센다. 마감이 없으면 None → 수명주기 없음.
            "deadline_ts": dl.parse_deadline(req.get("deadline")),
            "lifecycle": {"reminders_sent": 0, "last_reminder_at": None,
                          "expired": False, "auto_applied": False, "finalized": False},
        }
        offs[part] = nxt
        save_state(state)
        print(f"posted {rid} -> #{num} thread {thread_id} msg {msg['id']}", flush=True)


async def delete_later(channel_id: str, message_id: str, secs: int) -> None:
    await asyncio.sleep(secs)
    code, _ = api("DELETE", f"/channels/{channel_id}/messages/{message_id}")
    print(f"deleted {message_id} -> {code}", flush=True)


_MENTION_CHARS_RE = re.compile(r"[#@]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+")


def _clean_thread_name(raw: str, limit: int = 60) -> str:
    """스레드 이름 후보를 Discord 규칙에 맞게 다듬는다(순수).

    - 줄바꿈·연속 공백을 한 칸으로 접고 앞뒤 공백을 지운다.
    - 멘션을 유발하는 `#`·`@` 를 지운다.
    - limit 자를 넘으면 첫 문장까지만, 첫 문장도 넘으면 limit 에서 자른다.
    비었으면 "" 을 돌려준다(호출부가 다음 후보로 넘어가게).
    """
    s = (raw or "").replace("\r", " ").replace("\n", " ").strip()
    s = re.sub(r"\s+", " ", s)
    s = _MENTION_CHARS_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    if len(s) > limit:
        first = _SENTENCE_SPLIT_RE.split(s, maxsplit=1)[0].strip()
        if first and len(first) <= limit:
            s = first
        else:
            # 문장 경계가 없으면 limit 에서 자르되, 단어(공백) 중간에서 끊기지 않게
            # 마지막 공백 앞에서 자른다(공백이 너무 앞이면 그냥 limit 절단).
            cut = s[:limit].rstrip()
            sp = cut.rfind(" ")
            if sp >= limit // 2:
                cut = cut[:sp].rstrip()
            s = cut
    return s


def _result_thread_name(tid: str, req_title: str | None,
                        task_title: str | None = None, limit: int = 60) -> str:
    """결과 스레드 이름을 정한다(순수, API 호출 없음).

    우선순위: ① 요청 원문 제목 → ② task 제목 → ③ `결과 {tid}` 폴백.
    각 후보는 `_clean_thread_name` 으로 다듬고, 비면 다음 후보로 넘어간다.
    """
    for raw in (req_title, task_title):
        name = _clean_thread_name(raw or "", limit)
        # 후보가 task_id 그 자체면 제목이 아니라 폴백 신호다(dispatcher 가 title 없는
        # task 의 title 을 task_id 로 채운다). 그런 값은 건너뛰고 다음 후보로.
        if name and name != tid:
            return name
    return f"결과 {tid}"[:limit]


def _task_title_from_queue(tid: str) -> str | None:
    """`state/dispatch.queue.jsonl` 에서 task_id 의 title 을 찾는다(마지막 항목 우선).

    결과 스레드 이름의 3순위 폴백. 파일이 없거나 못 찾으면 None.
    """
    path = os.path.join(ROOT, "state", "dispatch.queue.jsonl")
    title = None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if (rec.get("task_id") == tid
                        and (rec.get("title") or "").strip()
                        and rec["title"].strip() != tid):
                    title = rec["title"]
    except OSError:
        return None
    return title


# ---------------------------------------------------------------- result embed format
#
# 결과 답장은 Embed 로 보낸다. 평문 한 덩어리(헤더 + 파이프 나열 + 굵게 남발)는 모바일에서
# 벽처럼 보이고 내부 task_id 가 맨 위를 잡아먹었다. Embed 는 제목/본문/색/필드를 분리해
# 계층이 보이게 한다. 아래 한도는 Discord 문서 기준(메시지 1건 합계 6000자).
EMBED_TITLE_LIMIT = 256
EMBED_DESC_LIMIT = 4096
EMBED_FIELD_NAME_LIMIT = 256
EMBED_FIELD_VALUE_LIMIT = 1024
EMBED_FOOTER_LIMIT = 2048
EMBED_TOTAL_LIMIT = 6000      # 한 메시지에 실리는 모든 embed 의 title+desc+fields+footer 합
EMBED_MAX_PER_MSG = 10        # 한 메시지에 실을 수 있는 embed 개수
RESULT_FIELDS_GROUP_LIMIT = 3500  # 필드 묶음 하나가 한 임베드에서 차지할 상한(6000자 예산 안쪽)
RESULT_FOOTER_TEXT = "키링 오케스트레이터"

STATUS_COLORS = {"done": 0x2ECC71, "needs_user": 0xF1C40F, "failed": 0xE74C3C}
STATUS_LABELS = {"done": "완료", "needs_user": "사용자 확인 필요", "failed": "실패"}


def _result_status_key(status: str | None, needs_user: bool = False) -> str:
    """결과 상태를 embed 색·아이콘 키로 정규화한다(순수).

    status 가 문자열이 아니면(예: 숫자 1) 알 수 없는 상태로 본다 — `.strip()` 이
    예외를 던져 같은 배치 뒤 결과들이 처리되지 않는 것을 막는다(#1).
    """
    s = status.strip().lower() if isinstance(status, str) else ""
    if needs_user or s == "needs_user":
        return "needs_user"
    if s in STATUS_COLORS:
        return s
    return "done" if not s else s


def _status_icon(key: str) -> str:
    return {"done": "✅", "needs_user": "⚠️", "failed": "❌"}.get(key, "📋")


def _status_color(key: str) -> int:
    return STATUS_COLORS.get(key, 0x95A5A6)  # 모르는 상태는 회색


RESULT_TITLE_SUMMARY_LIMIT = 60  # summary 에서 뽑는 결과 제목 최대 길이


def _result_embed_title(tid: str, req_title: str | None,
                        task_title: str | None, status_key: str,
                        result_title: str | None = None,
                        summary: str | None = None) -> str:
    """결과 embed 제목 = 아이콘 + **결과가 무엇인지**. task_id 는 절대 넣지 않는다(순수).

    결과 제목은 '무엇을 했는지'를 말해야 한다. 예전엔 요청 제목(사용자가 시킨 문장)을
    그대로 제목으로 써서, 나중에 채널을 보면 무슨 결과인지 알 수 없고 사용자 말이 반복된
    것처럼 보였다(2026-12-11 실측: 승관님 "도대체 왜 디스코드로 응답을 안보내냐"). 그래서
    요청 제목은 제목 후보에서 **뺀다**(본문 '요청' 필드로 내려 맥락만 남긴다).

    우선순위: 결과 payload 의 title → summary 첫 문장(60자 이내) → task_title → 폴백.
    """
    icon = _status_icon(status_key)
    name = ""
    if isinstance(result_title, str) and result_title.strip():
        name = _clean_thread_name(result_title, EMBED_TITLE_LIMIT - 3)
    if not name and isinstance(summary, str) and summary.strip():
        first = summary.strip().splitlines()[0].strip()
        name = _clean_thread_name(first, RESULT_TITLE_SUMMARY_LIMIT)
    if not name:
        name = _clean_thread_name(task_title or "", EMBED_TITLE_LIMIT - 3)
    if name and name != tid:
        return f"{icon} {name}"[:EMBED_TITLE_LIMIT]
    return f"{icon} 요청 처리 결과"


_FENCE_OPEN_RE = re.compile(r"^\s*```")   # 여는 울타리(```python 처럼 info string 허용)
_FENCE_CLOSE_RE = re.compile(r"^\s*```+\s*$")  # 닫는 울타리: 뒤에 공백만 와야 한다


def _format_summary(summary: str) -> str:
    """본문 마크다운 후처리(순수).

    `a | b | c | d` 처럼 파이프로 여러 정보를 한 줄에 밀어넣은 **연속된 줄 묶음**은
    모바일에서 줄바꿈이 지저분하게 깨진다. 그런 묶음(2줄 이상, 각 줄 파이프 2개 이상)은
    코드블록으로 감싸 고정폭으로 정렬한다. 파이프를 `\\n` 으로 바꾸지는 않는다(표가
    깨질 위험). 한 줄짜리 파이프 줄은 손대지 않는다.

    울타리 판정: 닫는 울타리는 **뒤에 공백만 오는** ```` ``` ```` 줄만 인정한다.
    코드블록 안의 ```` ```example ```` 처럼 꼬리 글이 붙은 줄은 닫는 울타리가 아니므로
    상태를 바꾸지 않는다(내부 줄에 울타리를 끼워 넣던 버그 방지).
    """
    text = (summary or "").replace("\r", "")
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    in_fence = False
    while i < len(lines):
        line = lines[i]
        if not in_fence and _FENCE_OPEN_RE.match(line):
            in_fence = True
            out.append(line)
            i += 1
            continue
        if in_fence:
            # 코드블록 안: 닫는 울타리(뒤 공백만)일 때만 상태를 내린다.
            if _FENCE_CLOSE_RE.match(line):
                in_fence = False
            out.append(line)  # 내부 줄은 그대로 둔다(파이프 줄도 손대지 않음).
            i += 1
            continue
        if lines[i].count("|") >= 2:
            j = i
            run = []
            while (j < len(lines) and lines[j].count("|") >= 2
                   and not lines[j].strip().startswith("```")):
                run.append(lines[j].rstrip())
                j += 1
            if len(run) >= 2:
                out.append("```")
                out.extend(run)
                out.append("```")
                i = j
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out).strip()


def _fence_open_after(raw: str, was_open: bool) -> bool:
    """청크 텍스트(raw)를 줄 단위로 훑어 코드펜스가 열린 채 끝나는지 판정한다(#2).

    백틱 부분문자열이 아니라 **줄**이 펜스인지로 센다: 앞 공백을 뗀 뒤 ```로 시작하는
    줄만 펜스다. `Use three backticks (```) in the example.` 같은 인라인 백틱은 펜스가
    아니므로 열림으로 오판하지 않는다. 열림/닫힘 상태는 청크 경계를 넘겨 이월된다.
    """
    open_ = was_open
    for line in raw.split("\n"):
        if line.lstrip().startswith("```"):
            open_ = not open_
    return open_


def _id_le(a, b) -> bool:
    """Discord 스노플레이크 id 를 숫자로 비교: a <= b (#8).

    두 값이 모두 숫자 문자열이면 정수 비교(자릿수가 달라도 정확). 하나라도 숫자가
    아니면 문자열 비교로 폴백한다(워터마크가 깨져도 예외 없이 동작).
    """
    try:
        return int(a) <= int(b)
    except (TypeError, ValueError):
        return str(a) <= str(b)


def _split_text_on_boundary(text: str, limit: int) -> list[str]:
    """긴 본문을 문단 → 줄 → 문장 → 단어 경계에서 자르되 코드울타리 길이를 포함한다.

    코드펜스 상태는 **청크마다 이월**한다: 들어온 상태(reopen)와 이 청크 안의 원본
    울타리 수를 XOR 해 다음 청크의 열림 상태를 구한다. 그래서 펜스 안에서 시작한
    청크에 원본 울타리가 하나도 없어도 다음 청크도 계속 열린 채로 이어진다.

    닫는 울타리 4자를 미리 예약해 piece 가 limit 을 넘지 않게 하고, 만에 하나 넘으면
    **원본 rest** 를 새 cut 으로 다시 잘라 글자를 잃거나 중복시키지 않는다.
    """
    text = (text or "").strip()
    if not text:
        return []
    if limit <= 8:
        return [text[:limit]]
    parts: list[str] = []
    rest = text
    reopen = False
    while rest:
        prefix = "```\n" if reopen else ""
        # 닫는 울타리 4자("```\n")를 항상 예약해 piece 가 limit 을 넘지 않게 한다.
        budget = limit - len(prefix) - 4
        if budget < 16:
            budget = max(8, limit - len(prefix) - 4)
        if len(rest) <= budget:
            cut = len(rest)
        else:
            window = rest[:budget]
            cut = window.rfind("\n\n")
            if cut < budget // 2:
                cut = window.rfind("\n")
            if cut < budget // 2:
                cut = -1
                for m in re.finditer(r"[.!?。！？][\s\"')\]]", window):
                    if m.end() >= budget // 2:
                        cut = m.end()
            if cut < budget // 2:
                cut = window.rfind(" ")
            if cut < budget // 2:
                cut = len(window)
            if cut <= 0:
                cut = budget
        # cut 이 백틱 묶음(```) 한가운데를 가르면 그 묶음 앞으로 물린다(펜스 오판 방지).
        if 0 < cut < len(rest) and rest[cut] == "`":
            k = cut
            while k > 0 and rest[k - 1] == "`":
                k -= 1
            e = cut
            while e < len(rest) and rest[e] == "`":
                e += 1
            # #1: 물린 위치가 0 이 되면 rest 가 전진하지 못해 무한 루프·빈 청크가 된다.
            # 백틱 묶음이 rest 맨 앞까지 닿아(k==0) 0 으로 물릴 상황이면 펜스 정렬을 포기하고
            # 원래 cut 을 유지한다(진행 보장이 펜스 보존보다 우선).
            if e - k >= 3 and k > 0:
                cut = k
        # 어떤 경로로도 cut 이 0 이하가 되지 않게 보장한다(빈 청크·무한 루프 방지).
        if cut <= 0:
            cut = max(1, min(budget, len(rest)))
        chunk = rest[:cut]
        raw = chunk.rstrip()
        opens_next = _fence_open_after(raw, reopen)
        piece = prefix + raw + ("\n```" if opens_next else "")
        # 방어: 어떤 이유로든 limit 을 넘으면 원본 rest 를 새 cut 으로 다시 자른다.
        if len(piece) > limit:
            overflow = len(piece) - limit
            cut = max(0, cut - overflow)
            # #1: 다시 자른 cut 이 0 이 되면 rest 가 전진하지 못한다. 최소 1자는 소비한다.
            if cut <= 0:
                cut = 1
            raw = rest[:cut].rstrip()
            opens_next = _fence_open_after(raw, reopen)
            piece = prefix + raw + ("\n```" if opens_next else "")
        parts.append(piece)
        tail = rest[cut:]
        if opens_next:
            # #3: 코드블록이 열린 채 이어지면 다음 코드 줄의 들여쓰기를 보존한다.
            # 앞쪽 개행만 정리하고 공백은 남긴다(펜스 재개 뒤 들여쓰기가 살아난다).
            rest = tail.lstrip("\n")
        else:
            # 산문 경계는 기존대로 공백까지 정리한다.
            rest = tail.lstrip()
        if not rest.strip():
            break
        reopen = opens_next
    return parts


def _compose_result_body(summary: str, detail: str | None) -> str:
    """결과 embed 본문 = summary 뒤에 detail(긴 보고)을 이어 붙인다(#59, 순수).

    detail 이 없으면 summary 그대로(하위호환). 둘 다 있으면 빈 줄 하나로 구분한다.
    """
    summary = summary or ""
    if not detail or not isinstance(detail, str) or not detail.strip():
        return summary
    if not summary.strip():
        return detail
    return summary.rstrip() + "\n\n" + detail.strip()


def _build_result_embeds(status: str | None, needs_user: bool, title: str,
                         body: str, fields: list[dict] | None = None,
                         ts: str | None = None,
                         detail: str | None = None) -> list[list[dict]]:
    """결과 하나를 embed 메시지 묶음으로 만든다(순수).

    반환: [[embed, ...], ...] — 바깥 리스트는 '메시지' 단위. 한 메시지 합계가
    EMBED_TOTAL_LIMIT 을 넘으면 다음 메시지로 넘긴다. 식별 footer 는 메시지마다,
    timestamp 는 마지막 embed 에만.

    `detail`(#59): 긴 보고 본문. summary 뒤에 이어 붙여 같은 description 으로 흘려보낸다.
    4096자를 넘으면 기존 `_split_text_on_boundary` 가 여러 embed 로 나눈다.
    """
    key = _result_status_key(status, needs_user)
    color = _status_color(key)
    fields = fields or []
    title = (title or "")[:EMBED_TITLE_LIMIT]
    body = _compose_result_body(body, detail)
    chunks = _split_text_on_boundary(_format_summary(body), EMBED_DESC_LIMIT) or [""]
    stamp = ts or datetime.now(timezone.utc).isoformat()

    # footer 는 한 메시지의 6000자 합계에 들어가므로 예산에서 뺀다. timestamp 는
    # Discord 합계에 포함되지 않으므로 예산에 넣지 않는다(넣으면 불필요하게 메시지가 갈라짐).
    reserved = len(RESULT_FOOTER_TEXT)
    budget = EMBED_TOTAL_LIMIT - reserved

    # 임베드 한 장의 글자 수(title+description+fields). footer 는 따로 센다.
    def _embed_len(embed: dict) -> int:
        return (len(embed.get("title") or "") + len(embed.get("description") or "")
                + sum(len(x.get("name", "")) + len(x.get("value", ""))
                      for x in embed.get("fields") or []))

    # 필드는 25개/1024자 제한과 별개로 한 임베드에 다 넣으면 6000자를 넘는다.
    # 그래서 필드를 여러 임베드로 나눠 담을 수 있는 묶음으로 자른다.
    field_groups: list[list[dict]] = []
    group: list[dict] = []
    group_len = 0
    for x in fields[:25]:
        xlen = len(x.get("name", "")) + len(x.get("value", ""))
        if group and (group_len + xlen) > RESULT_FIELDS_GROUP_LIMIT:
            field_groups.append(group)
            group, group_len = [], 0
        group.append(x)
        group_len += xlen
    if group:
        field_groups.append(group)

    # 임베드 순서: 첫 본문(+들어가면 필드) → 남은 필드 묶음 → 나머지 본문.
    units: list[dict] = []
    head: dict = {"color": color, "description": chunks[0]}
    if title:
        head["title"] = title
    units.append(head)
    for fg in field_groups:
        fg_len = sum(len(x.get("name", "")) + len(x.get("value", "")) for x in fg)
        if _embed_len(units[-1]) + fg_len <= EMBED_DESC_LIMIT:
            units[-1]["fields"] = (units[-1].get("fields") or []) + fg
        else:
            units.append({"color": color, "fields": fg})
    for chunk in chunks[1:]:
        units.append({"color": color, "description": chunk})

    messages: list[list[dict]] = []
    cur: list[dict] = []
    cur_len = 0
    for u in units:
        ulen = _embed_len(u)
        if cur and (cur_len + ulen > budget
                    or len(cur) >= EMBED_MAX_PER_MSG):
            messages.append(cur)
            cur, cur_len = [], 0
        # 한 장이 예산을 넘더라도(방어) 단독 메시지로 내보내고 다음 장부터 새 메시지.
        cur.append(u)
        cur_len += ulen
    if cur:
        messages.append(cur)
    if not messages:
        messages = [[{"color": color, "description": "", "title": title}]]
    # 각 Discord 메시지에 식별 footer 를 둬야 sweep 이 분할된 모든 메시지를 관리한다.
    for message in messages:
        message[-1]["footer"] = {"text": RESULT_FOOTER_TEXT[:EMBED_FOOTER_LIMIT]}
    messages[-1][-1]["timestamp"] = stamp
    return messages


def _chunk_field_value(value: str, limit: int) -> list[str]:
    """필드 value 를 limit 이하 조각들로 자른다(끝을 버리지 않는다).

    가능하면 줄/문장/단어 경계에서 자르고, 경계가 없으면 단단히 자른다.
    """
    value = value or ""
    if len(value) <= limit:
        return [value]
    out: list[str] = []
    rest = value
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            cut = -1
            for m in re.finditer(r"[.!?。！？][\s\"')\]]", window):
                if m.end() >= limit // 2:
                    cut = m.end()
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        out.append(rest[:cut])
        rest = rest[cut:].lstrip()
    if rest:
        out.append(rest)
    return out


def _build_result_fields(res: dict, meta: dict, is_suffix: bool,
                         req_title: str | None = None) -> list[dict]:
    """결과에서 구조화 필드를 뽑는다(순수). 본문에 task_id 를 넣지 않기 위한 자리.

    다음 행동이 필드 한도(1024자)를 넘으면 **끝을 버리지 않고** 이어지는 필드
    ("다음 행동 (2)", …)로 나눈다. 짧은 값은 한 필드 그대로.

    요청 제목은 결과 제목에서 빠졌으므로 **'요청' 필드로 내려** 맥락만 남긴다(후속은
    '이어받은 작업' 필드). 결과 제목이 '무엇을 했는지'를 말하게 하기 위함이다.
    """
    fields: list[dict] = []
    if is_suffix:
        parent_title = _clean_thread_name(vocab.display_title(meta.get("title")) or "", EMBED_FIELD_VALUE_LIMIT)
        if parent_title:
            fields.append({"name": "이어받은 작업", "value": parent_title,
                           "inline": False})
    else:
        rt = _clean_thread_name(req_title or "", EMBED_FIELD_VALUE_LIMIT)
        if rt:
            fields.append({"name": "요청", "value": rt, "inline": False})
    nxt = res.get("next_action") or res.get("next") or ""
    if not isinstance(nxt, str):
        try:
            nxt = json.dumps(nxt, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            nxt = str(nxt)
    nxt = nxt.strip()
    if nxt:
        pieces = _chunk_field_value(nxt, EMBED_FIELD_VALUE_LIMIT)
        for idx, piece in enumerate(pieces):
            name = "다음 행동" if idx == 0 else f"다음 행동 ({idx + 1})"
            fields.append({"name": name, "value": piece, "inline": False})
    return fields[:25]


def _result_plaintext_fallback(tid: str, status: str, summary: str,
                               matched_key: str, is_suffix: bool,
                               detail: str | None = None) -> str:
    """embed 생성이 실패했을 때 쓰는 기존 평문 형식(원문 유실 방지, 순수)."""
    icon = "✅" if status == "done" else ("⚠️" if status else "")
    header = f"{icon} **요청 처리 결과** ({tid})"
    if is_suffix:
        header += f"\n↳ 후속 결과 · 부모 요청: {matched_key}"
    body = _compose_result_body(summary, detail)
    return f"{header}\n{body[:1700]}\n\n확인하셨으면 아래 **확인** 버튼을 눌러 이 결과 메시지를 정리하세요.".strip()


def archive_thread(state: dict, tid: str) -> bool:
    """스레드를 **삭제하지 않고 아카이브(접기)만** 한다. 승관님이 나중에 열어볼 수 있어야 한다.

    승관님 2026-12-11 지시: "응답은 스레드로 확인할 수 있게". 문제는 스레드가 5분 뒤
    DELETE 되던 것이었지 스레드 자체가 아니었다. 결과·결정 스레드는 지우지 않고 접기만 한다.
    """
    code, _ = api("PATCH", f"/channels/{tid}",
                  {"archived": True, "auto_archive_duration": THREAD_ARCHIVE_DURATION})
    print(f"archive thread {tid} -> {code}", flush=True)
    return code in (200, 204)


def _ensure_thread_open(tid: str) -> None:
    """아카이브된 스레드에 게시하기 전에 연다(공개 스레드는 새 글에서 자동 unarchive 되지만
    명시적으로 연다). 실패해도 게시를 막지 않는다(자동 unarchive 에 맡긴다)."""
    code, _ = api("PATCH", f"/channels/{tid}", {"archived": False})
    print(f"open thread {tid} -> {code}", flush=True)


def _result_thread_for(state: dict, tid: str, req_msg: dict) -> str | None:
    """결과 스레드를 확보한다. 이미 있으면 그 id 를, 없으면 만든다.

    결과는 이 스레드에 넣는다(부모 채널엔 포인터만). 스레드는 지우지 않고 아카이브한다.

    1순위: 원 요청 메시지에 딸린 스레드(POST /channels/{ch}/messages/{msg}/threads).
    2순위(폴백): 원 요청 메시지가 이미 삭제돼 있으면(400 Unknown Message 10008) 그 메시지에
      스레드를 만들 수 없다. 이때는 **부모 채널 본문 폴백 대신** 채널에 새 공개 스레드를
      만든다(POST /channels/{ch}/threads, type 11). 스레드 이름은 같은 규칙
      (_result_thread_name)을 쓰고, 요청 제목을 못 얻으면 task 제목 → `결과 {tid}` 로 내려간다.

    중복 방지:
      - 성공한 스레드는 곧바로 result_threads 에 캐시해 같은 task 에 두 번 만들지 않는다.
      - 메시지 스레드가 '메시지 없음(10008)'으로 실패한 사실을 result_thread_msg_gone 에
        남겨, 다음 폴에서 같은 실패 POST 를 다시 시도하지 않고 바로 채널 스레드로 간다.
    """
    rthreads = state.setdefault("result_threads", {})
    cached = rthreads.get(tid)
    if cached:
        code, ch = api("GET", f"/channels/{cached}")
        if code == 200 and isinstance(ch, dict):
            return cached
        # 일시 오류(429·5xx·기타)에는 캐시를 **유지**하고 그 스레드를 계속 쓴다. 검증이
        # 일시적으로 실패했다고 매핑을 지우면 같은 task 에 새 스레드가 또 만들어져
        # (중복) 이후 결과·후속 라우팅이 엉킨다. 스레드가 **정말 없음(404/403)**이
        # 확인될 때만 캐시를 비우고 새로 만든다.
        if code in (403, 404):
            rthreads.pop(tid, None)
        else:
            print(f"result thread cache GET {cached} -> {code} (transient, keep cached)", flush=True)
            return cached
    msg_id = req_msg.get("message_id")
    has_msg = bool(msg_id) and msg_id not in ("0", 0)
    if not has_msg and not req_msg.get("channel_id"):
        return None
    req_title = (req_msg.get("title") or "").strip()
    if not req_title and has_msg:
        code, m = api("GET",
                      f"/channels/{req_msg['channel_id']}/messages/{msg_id}")
        if code == 200 and isinstance(m, dict):
            content = (m.get("content") or "").strip()
            if content:
                req_title = content.splitlines()[0]
    task_title = _task_title_from_queue(tid)
    name = _result_thread_name(tid, req_title, task_title)
    msg_gone = state.setdefault("result_thread_msg_gone", [])
    if has_msg and tid not in msg_gone:
        code, th = api(
            "POST",
            f"/channels/{req_msg['channel_id']}/messages/{msg_id}/threads",
            {"name": name, "auto_archive_duration": THREAD_ARCHIVE_DURATION})
        if code in (200, 201) and isinstance(th, dict) and th.get("id"):
            rthreads[tid] = th["id"]
            wm = state.setdefault("result_sweep_watermark", {})
            wm.setdefault(th["id"], str(msg_id))
            save_state(state)
            print(f"result thread created {tid} -> {th['id']}", flush=True)
            return th["id"]
        # 10008(Unknown Message) = 원 메시지가 삭제됨 → 다시 시도하지 않고 채널 스레드로.
        body = th if isinstance(th, dict) else {}
        if code == 404 or body.get("code") == 10008:
            msg_gone.append(tid)
            state["result_thread_msg_gone"] = msg_gone[-500:]
            print(f"result thread: original message gone for {tid} ({code} {body.get('code')})"
                  f" — falling back to channel thread", flush=True)
        else:
            print(f"result thread create failed {code} {th}", flush=True)
            return None
    # 폴백: 원 메시지가 없으니 부모 채널에 공개 스레드를 새로 만든다(부모엔 포인터만).
    parent_ch = req_msg.get("channel_id") or state.get("channel_id")
    if not parent_ch:
        return None
    code, th = api("POST", f"/channels/{parent_ch}/threads",
                   {"name": name, "type": 11,
                    "auto_archive_duration": THREAD_ARCHIVE_DURATION})
    if code in (200, 201) and isinstance(th, dict) and th.get("id"):
        rthreads[tid] = th["id"]
        # 워터마크를 생성 시점에 심는다. 스레드 id 는 생성 시점의 snowflake 이므로 이후
        # 글은 모두 더 큰 id → 회수 대상이 된다. 첫 스윕이 '최신 메시지=기준선'으로 잡아
        # 그 이전(첫 스윕 전 도착한) 사용자 후속 글을 영영 놓치는 일을 막는다.
        wm = state.setdefault("result_sweep_watermark", {})
        wm.setdefault(th["id"], str(th["id"]))
        save_state(state)
        print(f"result thread created (channel fallback) {tid} -> {th['id']}", flush=True)
        return th["id"]
    print(f"result thread channel-fallback create failed {code} {th}", flush=True)
    return None


def _post_pointer(state: dict, parent_ch: str, tid: str, thread_id: str,
                  status_key: str, title: str) -> None:
    """부모 채널에 '결과 → 스레드' 포인터 한 줄을 남긴다(스레드 링크 포함)."""
    if not parent_ch or parent_ch == thread_id:
        return
    icon = _status_icon(status_key)
    content = f"{icon} 결과 → <#{thread_id}>"
    if title:
        content += f" · {title}"[:1900]
    code, _ = api("POST", f"/channels/{parent_ch}/messages",
                  {"content": content[:1900], "allowed_mentions": {"parse": []}})
    print(f"pointer {tid} -> {code} (parent {parent_ch}, thread {thread_id})", flush=True)


def _emit_result_decisions(state: dict, tid: str, res: dict) -> None:
    """결과 payload 에 결정이 있으면 각각 decision_requests 토픽으로 올린다(별도 스레드).

    브리지의 _post_new_questions 가 이 토픽을 소비해 질문 스레드를 만든다 — 즉 'router.sh ask'
    와 같은 경로다. 부모 채널 요약에 섞지 않고 결정마다 스레드를 따로 만든다.
    """
    decs = res.get("decisions")
    if not isinstance(decs, list) or not decs:
        return
    emitted = state.setdefault("result_decisions_emitted", [])
    for i, d in enumerate(decs):
        if not isinstance(d, dict):
            continue
        rid = f"{tid}-dec{i}"
        if rid in emitted:
            continue
        payload = dict(d)
        payload.setdefault("request_id", rid)
        payload.setdefault("task_id", tid)
        if res.get("session") and not payload.get("session"):
            payload["session"] = res.get("session")
        if produce(REQ_TOPIC, payload):
            emitted.append(rid)
            state["result_decisions_emitted"] = emitted[-500:]
            save_state(state)
            print(f"result decision emitted {rid}", flush=True)


def _question_live(meta: dict, now=None) -> bool:
    """질문 스레드가 지금 결과를 받을 수 있는지.

    살아있음 = 정리(cleaned) 안 됨 + 스레드 있음 + 정리 예정 시각(cleanup_due)이 아직 안 지남.
    한 task 에 질문이 여럿일 수 있어서, 결과는 **살아있는** 질문 스레드를 골라야 한다.
    """
    if not meta or meta.get("cleaned") or not meta.get("thread_id"):
        return False
    due = meta.get("cleanup_due")
    if now is not None and due is not None and int(due) <= now:
        return False
    return True


def _resolve_request(state: dict, tid: str, now=None):
    """결과의 task_id 를 등록된 요청/질문에 매칭한다.

    부모 후보는 두 곳이다:
      - `requests`: q-keyring 채널에 사용자가 쓴 일반 메시지 요청(task_id=req-<mid>).
      - `questions`: `publish-request`/`ask` 로 만든 결정 질문(request_id 키 + task_id 필드).
        결정 질문은 requests 에 등록되지 않으므로, 이걸 안 뒤지면 그 결과 답장이
        구조적으로 원 스레드에 붙지 않는다(결정 질문 결과 답장 갭).

    후속 작업은 부모 task_id 에 접미사를 붙여 결과를 발행한다
    (예: `req-123-fixabc`, `req-123-retry1`). 그래서:
      1) 정확 일치가 있으면 그것.
      2) 없으면 `<등록된 키>-` 로 시작하는 가장 긴 부모를 고른다
         (req-A 와 req-A-fix 가 둘 다 등록돼 있으면 긴 쪽 우선 — 엉뚱한 요청 방지).

    결정 질문은 한 task 에 여럿일 수 있다(dispatcher 가 `{tid}-dp1`·`{tid}-dp2`·`{tid}-approve`
    처럼 task_id 는 같고 request_id 는 다른 질문을 만든다). 그래서 질문 후보가 여럿이면
    **살아있는(live) 질문을 먼저** 고른다: 정리됐거나 cleanup_due 가 지난 질문을 골라
    결과 답장이 스킵되는 일을 막는다. 삽입 순서에 기대지 않는다.
    반환: (matched_key, is_suffix, from_questions).
      - requests 매칭이면 matched_key 는 requests 의 키, from_questions=False.
      - questions 매칭이면 matched_key 는 questions 의 키(request_id), from_questions=True.
      - 없으면 (None, False, False).
    """
    reqs = state.get("requests") or {}
    if tid in reqs:
        return tid, False, False
    best = None
    for cand in reqs:
        if not cand:
            continue
        if tid.startswith(cand + "-") and (best is None or len(cand) > len(best)):
            best = cand
    if best:
        return best, True, False
    # 결정 질문(questions): request_id 키와 task_id 필드 둘 다 부모 후보.
    # 후보를 모아 (정확일치 여부, 키 길이, 살아있음, 최신순) 순으로 고른다.
    qs = state.get("questions") or {}
    cands = []  # (is_exact, key_len, is_live, created_at, rid)
    for rid, meta in qs.items():
        keys = {rid}
        if meta.get("task_id"):
            keys.add(str(meta["task_id"]))
        is_live = _question_live(meta, now)
        created = int(meta.get("created_at") or 0)
        for key in keys:
            if not key:
                continue
            if tid == key:
                cands.append((True, len(key), is_live, created, rid))
            elif tid.startswith(key + "-"):
                cands.append((False, len(key), is_live, created, rid))
    if not cands:
        return None, False, False
    # 1) 살아있는 후보만 먼저 — 정확일치 > 긴 키 > 최신.
    # 2) 살아있는 게 없으면 전체에서 같은 순서로 고른다(호출부가 스킵 로그를 남긴다).
    live = [c for c in cands if c[2]]
    pool = live or cands
    pool.sort(key=lambda c: (c[0], c[1], c[3]), reverse=True)
    chosen = pool[0]
    return chosen[4], not chosen[0], True


def _tid_from_rec_key(rec_key: str) -> str:
    """폴백 스레드 캐시 키(`tid:partition:offset`)에서 task_id 를 복원한다."""
    rk = str(rec_key)
    parts = rk.rsplit(":", 2)
    return parts[0] if len(parts) == 3 else rk


def _orphan_result_thread_name(tid: str, task_title: str | None,
                               summary: str | None, limit: int = 60) -> str:
    """폴백 스레드 이름(순수). task 제목이 결과를 구분하지 못하면 결과 요약 첫 줄을 덧붙인다.

    예전엔 task_id 당 스레드 하나라 같은 task 의 서로 다른 결과가 한 스레드에 몰려
    어느 요청의 결과인지 알 수 없었다(2026-12-12 승관님 "이렇게 앞으로 보내지마라").
    이제 결과마다 스레드가 하나이므로, 제목도 결과마다 달라야 한다:
      · task 제목이 있고 task_id 와 다르면 → 그 제목
      · 결과 요약 첫 줄이 있으면 → 제목 뒤에 ` · 요약` 으로 덧붙여 구분
      · 둘 다 없으면 → `결과 {tid}`
    """
    base = _clean_thread_name(task_title or "", limit)
    if not base or base == tid:
        base = ""
    extra = ""
    if isinstance(summary, str) and summary.strip():
        first = summary.strip().splitlines()[0].strip()
        extra = _clean_thread_name(first, limit)
    if base and extra and extra != base:
        return f"{base} · {extra}"[:limit]
    if base:
        return base[:limit]
    if extra:
        return extra[:limit]
    return f"결과 {tid}"[:limit]


def _orphan_thread_for(state: dict, tid: str, rec_key: str | None = None,
                       summary: str | None = None) -> str | None:
    """브리지가 모르는 task(앱 채팅에서 태어난 task 등)의 결과 스레드를 확보한다.

    `_resolve_request` 가 requests/questions 에서 못 찾은 task_id 는 원 요청 메시지가
    없다(디스코드에 쓴 요청이 아니라서). 이때 결과를 버리지 않고 q-keyring 채널에
    공개 스레드를 만들어 거기에 결과를 넣는다(승관님 2026-12-11 "키링 구조에 맞게 루프가
    돌게"). 부모 채널엔 포인터 한 줄만.

    **결과 1건 = 스레드 1건**: 캐시 키를 task_id 가 아니라 결과 레코드 고유값
    (`tid:partition:offset`)으로 잡아, 같은 task 의 서로 다른 결과가 한 스레드에 몰리지
    않게 한다. 같은 결과 레코드의 재처리(재시도·재폴)는 같은 스레드를 재사용한다(중복
    스레드 금지). 캐시 검증이 일시 실패하면 캐시를 유지한다(404/403만 비움).

    rec_key 가 없으면(구 호출) task_id 를 키로 쓴다(하위 호환).
    """
    parent_ch = state.get("channel_id")
    if not parent_ch:
        return None
    key = rec_key or tid
    othreads = state.setdefault("orphan_threads", {})
    cached = othreads.get(key)
    if cached:
        code, ch = api("GET", f"/channels/{cached}")
        if code == 200 and isinstance(ch, dict):
            return cached
        if code in (403, 404):
            othreads.pop(key, None)
        else:
            print(f"orphan thread cache GET {cached} -> {code} (transient, keep cached)", flush=True)
            return cached
    task_title = _task_title_from_queue(tid)
    name = _orphan_result_thread_name(tid, task_title, summary)
    code, th = api("POST", f"/channels/{parent_ch}/threads",
                   {"name": name, "type": 11,
                    "auto_archive_duration": THREAD_ARCHIVE_DURATION})
    if code in (200, 201) and isinstance(th, dict) and th.get("id"):
        othreads[key] = th["id"]
        # thread_id -> task_id 매핑을 남긴다(캐시 키가 결과 단위라 값만으론 task 를 못 되찾음).
        state.setdefault("orphan_thread_tasks", {})[str(th["id"])] = tid
        # 워터마크를 생성 시점 snowflake 로 심는다(첫 스윕 전 사용자 후속 글 회수).
        wm = state.setdefault("result_sweep_watermark", {})
        wm.setdefault(th["id"], str(th["id"]))
        save_state(state)
        print(f"orphan result thread created {tid} [{key}] -> {th['id']}", flush=True)
        return th["id"]
    print(f"orphan result thread create failed {tid} [{key}] -> {code} {th}", flush=True)
    return None


def _record_orphan_result(tid: str, part: str, offset: int, res: dict) -> None:
    """매칭 실패로 결과를 버릴 때 durable 목록(state/orphan_results.jsonl)에 남긴다.

    나중에 재전송·감사할 수 있게 원 레코드를 한 줄로 append 한다. 실패해도 본 흐름은
    막지 않는다(로그만).
    """
    try:
        path = os.path.join(ROOT, "state", "orphan_results.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"task_id": tid, "partition": part, "offset": offset,
               "ts": int(time.time()), "result": res}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        traceback.print_exc()


def _reply_result_sync(state: dict) -> None:
    """orchestration.results 를 따라가며, 요청/질문의 결과를 '원 스레드'에 올린다.
    - 일반 요청(requests): 원 요청 메시지에 결과 스레드를 확보해 그 안에 올린다.
    - 결정 질문(questions): 그 질문의 스레드(thread_id)에 결과를 답장한다. 결정 질문은
      requests 에 없어서 예전엔 이 경로가 통째로 스킵됐다(결정 질문 결과 답장 갭).
    - 후속 작업(부모 task_id + 접미사) 결과도 부모 스레드로 모은다(_resolve_request).
    - [확인] 버튼 → 결과 메시지/스레드 삭제. 안 누르면 sweep 이 정리.
    - 질문 스레드가 이미 정리 예정(cleanup_due 경과)/정리됨이면 답장을 시도하지 않고 로그만 남긴다(404 회피).
    """
    offs = state.setdefault("result_offsets", {})
    reqs = state.setdefault("requests", {})
    replied = state.setdefault("replied_results", [])
    halted_parts: set[str] = set()  # 이번 폴에서 일시 실패로 멈춘 파티션(#5)
    pending = state.get("pending_result_deliveries") or {}
    for rec in consume_new("orchestration.results", offs):
        part = str(rec.get("partition"))
        # #5: 앞 레코드가 일시 실패로 전달 보류됐으면 그 파티션의 뒤 레코드는 처리하지 않는다.
        #     (뒤 레코드가 오프셋을 실패 지점 너머로 전진시켜 앞 결과를 영구 유실하는 것을 막는다.)
        if part in halted_parts:
            continue
        # #7: 이미 일부 조각만 전달돼 pending 으로 미뤄 둔 레코드는 여기서 다시 처리하지 않는다
        #     (오프셋을 안 전진시켰으므로 consume 이 같은 레코드를 다시 준다 — 첫 조각 중복 게시 방지).
        #     나머지 조각은 _retry_pending_results 가 이어 붙인다. 이 파티션은 여기서 멈춰
        #     뒤 레코드가 pending 레코드를 건너뛰고 오프셋을 전진시키지 않게 한다(2차리뷰 Major3).
        if f"res:{part}:{rec.get('offset')}" in pending:
            halted_parts.add(part)
            continue
        nxt = int(rec.get("offset", 0)) + 1
        res = rec.get("parsed") or {}
        tid = res.get("task_id") or ""
        key = f"{part}:{rec.get('offset')}"
        # ④ 착지: DB(results) INSERT 가 성공해야만 이 레코드를 처리/오프셋 전진한다.
        #    전달이 실패해도 DB 에 남아 다음 폴·재생으로 재시도할 수 있다(토픽 24h 만료 무관).
        _sum0 = res.get("summary")
        _detail0 = res.get("detail")
        if not _ledger_land(part, rec.get("offset", 0), tid, res.get("status"),
                            _sum0 if isinstance(_sum0, str) else None,
                            _detail0 if isinstance(_detail0, str) else None):
            halted_parts.add(part)  # DB 오류 → 이 파티션 멈춤(오프셋 미전진), 다음 폴 재시도
            save_state(state)
            continue
        now = int(time.time())
        matched_key, is_suffix, from_questions = _resolve_request(state, tid, now)
        # 질문(questions) 매칭은 접두사와 무관하게 살린다. publish-request 는 접두사 없는
        # request_id/task_id 도 받으므로, 접두사 검사로만 거르면 그런 결정 질문의 결과가
        # 조용히 유실된다(오프셋만 전진). 일반 요청은 기존대로 접두사를 요구한다.
        is_orphan = False  # 브리지가 모르는 task(앱 채팅 등)의 결과를 폴백 스레드로 게시
        if key in replied:
            # 이미 답장 완료한 결과(재처리) — 조용히 오프셋만 전진.
            offs[part] = nxt
            save_state(state)
            continue
        if not matched_key:
            # 매칭 실패: 테스트 결과는 채널에 쌓이면 안 되므로 버린다(로그+기록은 남긴다).
            if tid.startswith("test-") or tid.startswith("e2e-"):
                print(f"result dropped {tid} p{part}o{rec.get('offset')}: "
                      f"test/e2e result discarded", flush=True)
                _record_orphan_result(tid, part, rec.get("offset", 0), res)
                offs[part] = nxt
                save_state(state)
                continue
            # 브리지가 모르는 task 라도 결과를 버리지 않는다. tid·상태가 정상이면
            # q-keyring 채널에 폴백 스레드를 만들어 거기에 게시한다(앱 채팅 task 결과).
            if tid and _result_status_key(res.get("status"), res.get("needs_user") is True):
                print(f"result unmatched {tid} p{part}o{rec.get('offset')}: "
                      f"no request/question — posting to orphan fallback thread", flush=True)
                is_orphan = True
                matched_key = tid  # task 제목 조회·추적 키로 사용
                from_questions = False
            else:
                print(f"result dropped {tid} p{part}o{rec.get('offset')}: "
                      f"no matching request/question (empty tid or bad status)", flush=True)
                _record_orphan_result(tid, part, rec.get("offset", 0), res)
                offs[part] = nxt
                save_state(state)
                continue
        if is_orphan:
            # 폴백 스레드 확보(캐시 재사용). 부모 채널엔 포인터 한 줄.
            meta = {}
            q_meta = None
            parent_ch = state.get("channel_id")
            # 결과 1건 = 스레드 1건: 레코드 고유 키로 캐시해 서로 다른 결과가 한 스레드에
            # 몰리지 않게 한다. summary 로 스레드 제목도 결과마다 구분한다.
            _orph_sum = res.get("summary") if isinstance(res.get("summary"), str) else None
            target_ch = _orphan_thread_for(state, tid, rec_key=f"{tid}:{part}:{rec.get('offset')}",
                                           summary=_orph_sum)
            is_result_thread = bool(target_ch)
            if not target_ch:
                print(f"result dropped {tid} p{part}o{rec.get('offset')}: "
                      f"orphan thread create failed", flush=True)
                _record_orphan_result(tid, part, rec.get("offset", 0), res)
                offs[part] = nxt
                save_state(state)
                continue
        else:
            # 부모 메타: 결정 질문이면 questions[request_id], 일반 요청이면 requests[task_id].
            if from_questions:
                q_meta = (state.get("questions") or {}).get(matched_key)
                meta = q_meta or {}
            else:
                meta = reqs[matched_key]
                # 이 요청의 task_id 로 등록된 질문 스레드가 있으면 그 스레드로 결과를 보낸다.
                # 한 task 에 질문이 여럿일 수 있으므로, 정리된 것/cleanup_due 지난 것을 건너뛰고
                # **살아있는** 질문 스레드를 고른다(삽입 순서에 기대지 않음).
                q_meta = None
                best_created = -1
                for q in (state.get("questions") or {}).values():
                    if q.get("task_id") not in (tid, matched_key):
                        continue
                    if not _question_live(q, now):
                        continue
                    created = int(q.get("created_at") or 0)
                    if created >= best_created:
                        best_created = created
                        q_meta = q
        # summary·status 가 문자열이 아닐 수 있다(예: status 숫자). `.strip()` 이 예외를
        # 던지면 이 배치 뒤 결과가 안 도므로 안전하게 문자열로 만든다(#1).
        _summary_raw = res.get("summary")
        if not _summary_raw:
            _summary_raw = res.get("status")
        summary = _summary_raw.strip() if isinstance(_summary_raw, str) else (
            "" if _summary_raw is None else str(_summary_raw))
        # detail(#59): summary 뒤에 이어 붙이는 긴 보고 본문. 없으면 None(하위호환).
        _detail_raw = res.get("detail")
        detail = _detail_raw.strip() if isinstance(_detail_raw, str) else (
            None if _detail_raw is None else str(_detail_raw).strip())
        if detail == "":
            detail = None
        status = res.get("status") or ""
        needs_user = res.get("needs_user") is True
        status_key = _result_status_key(status, needs_user)
        # Discord custom_id 는 100자 제한. 긴 task_id 를 넣으면 잘리면서 partition/offset 이
        # 사라져 서로 다른 결과가 같은 키로 덮인다(#5). 그래서 **task_id 없이** 결과 토픽의
        # (partition, offset)만으로 만든 짧고 유일한 키를 버튼과 추적에 함께 쓴다.
        button_cid = f"res:{part}:{rec.get('offset')}"
        components = [{"type": 1, "components": [
            {"type": 2, "style": 3, "label": "확인", "custom_id": button_cid},
        ]}]

        # 대상 스레드 결정. 결과는 **요청/작업별 스레드**에 넣고(승관님 2026-12-11 지시),
        # 부모 채널엔 포인터 한 줄만 둔다. 스레드는 지우지 않고 아카이브한다.
        #   (1) 일반 요청 → 원 요청 메시지에 결과 스레드 확보/재사용(_result_thread_for).
        #   (2) 결정 질문 → 그 질문의 스레드(thread_id)에 결과를 답장.
        #   (3) 브리지가 모르는 task(앱 채팅 등) → 폴백 스레드(_orphan_thread_for, 위에서 확보).
        parent_ch = state.get("channel_id")
        thread_q_meta = None  # 결과를 답장하는 대상이 '질문 스레드'일 때 그 메타
        if not is_orphan:
            target_ch = None
            is_result_thread = False
            if q_meta and q_meta.get("thread_id") and not q_meta.get("cleaned"):
                # 질문 스레드가 아직 살아있으면(아카이브 포함) 그 스레드에 결과를 답장한다.
                target_ch = q_meta["thread_id"]
                thread_q_meta = q_meta
                parent_ch = state.get("channel_id") or q_meta.get("parent_id")
                _ensure_thread_open(target_ch)
            elif from_questions and q_meta and q_meta.get("thread_id"):
                # 질문 스레드가 이미 정리(아카이브)됐다. 삭제가 아니라 접기만 했으므로 다시 열어
                # 결과를 답장한다 — 5분 뒤 정리해도 늦게 온 결과가 사라지지 않게(승관님 지시).
                target_ch = q_meta["thread_id"]
                thread_q_meta = q_meta
                parent_ch = state.get("channel_id") or q_meta.get("parent_id")
                code, _ = api("PATCH", f"/channels/{target_ch}", {"archived": False})
                if code not in (200, 204):
                    print(f"skip result reply {tid}: cannot reopen archived thread {target_ch} ({code})",
                          flush=True)
                    replied.append(key)
                    state["replied_results"] = replied[-500:]
                    offs[part] = nxt
                    save_state(state)
                    continue
                # 다시 연 스레드가 결과 답장 뒤 cleanup_threads 에서 또 접히도록 cleaned 를 내린다.
                # (cleaned=True 로 남으면 늦은 결과를 받은 스레드가 영영 열린 채 남는다.)
                q_meta["cleaned"] = False
                print(f"reopened archived question thread {target_ch} for late result {tid}", flush=True)
            elif from_questions:
                # 결정 질문인데 스레드 자체가 없다(옛 기록) → 답장할 곳이 없다. 로그만.
                print(f"skip result reply {tid}: question {matched_key} has no thread "
                      f"(cleaned={bool(q_meta and q_meta.get('cleaned'))})", flush=True)
                replied.append(key)
                state["replied_results"] = replied[-500:]
                offs[part] = nxt
                save_state(state)
                continue
            if not target_ch and not from_questions:
                # 일반 요청 → 원 요청 메시지에 결과 스레드 확보/재사용(지우지 않는다).
                target_ch = _result_thread_for(state, matched_key, meta)
                is_result_thread = bool(target_ch)
                if not target_ch:
                    # 스레드를 못 만들었다(원 메시지 없음 등) → 부모 채널로 폴백(포인터 없이 본문 게시).
                    target_ch = meta.get("channel_id") or state.get("channel_id")
                    is_result_thread = False
            if not target_ch:
                print(f"skip result reply {tid}: no target channel for {matched_key}", flush=True)
                replied.append(key)
                state["replied_results"] = replied[-500:]
                offs[part] = nxt
                save_state(state)
                continue
        ref = None
        if not is_result_thread and not (q_meta and q_meta.get("thread_id") == target_ch):
            if meta.get("message_id"):
                ref = {"message_id": meta["message_id"], "fail_if_not_exists": False}

        # 제목 = 아이콘 + '결과가 무엇인지'(요청 문장이 아니라). 요청 제목은 '요청' 필드로
        # 내려 맥락만 남긴다. 후속이면 부모 제목을 필드로.
        req_title = vocab.display_title((meta.get("title") or "").strip())
        task_title = _task_title_from_queue(matched_key)
        res_title = res.get("title") if isinstance(res.get("title"), str) else None
        title = _result_embed_title(tid, req_title, task_title, status_key,
                                    result_title=res_title, summary=summary)
        fields = _build_result_fields(res, meta, is_suffix, req_title=req_title)

        # embed 생성. 실패하면 기존 평문으로 폴백(원문 유실 방지).
        messages = None
        try:
            messages = _build_result_embeds(status, needs_user, title, summary, fields,
                                             detail=detail)
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 평문 폴백
            print(f"result embed build failed {tid}: {e!r} — falling back to plaintext", flush=True)
            messages = None

        sent_first = None
        sent_ids: list[str] = []
        retained = False   # 삭제 실패로 남은 조각을 추적으로 유지(평문 폴백 금지, #10)
        retryable = False  # 이번 폴에서 전달을 못 끝냄(429/5xx) → 오프셋 전진 보류(#4)
        partial = None     # #7: 일부 조각만 전달됨 → 미전송 조각을 다음 폴로 미룸(답장 완료 처리 금지)
        if messages:
            failed_post = False
            for mi, embeds in enumerate(messages):
                # 확인 버튼은 조각을 다 올린 뒤 첫 메시지에 PATCH 로 붙인다(#2):
                # 게시 도중 클릭이 와도 result_msgs 가 이미 완전한 묶음을 갖고 있다.
                payload = {"embeds": embeds, "allowed_mentions": {"parse": []}}
                if mi == 0:
                    # embed 미리보기가 안 뜨는 클라이언트에서 빈 메시지처럼 보이지 않게,
                    # 첫 메시지에 제목 한 줄을 content 폴백으로 둔다(embed 와 중복돼도
                    # 본문은 채널에서 바로 읽히는 게 낫다). content 는 embed 6000자 예산과
                    # 별개(메시지 2000자 한도)라 안전하다.
                    payload["content"] = title[:1900] if title else ""
                    if ref:
                        payload["message_reference"] = ref
                mcode, mmsg, rl = _post_with_retry(f"/channels/{target_ch}/messages", payload)
                print(f"replied result {tid} -> {mcode} (thread {target_ch}, embed msg {mi})", flush=True)
                if mcode not in (200, 201) or not isinstance(mmsg, dict) or not mmsg.get("id"):
                    failed_post = True
                    retryable = rl or mcode == 429 or (isinstance(mcode, int) and mcode >= 500)
                    break
                sent_ids.append(str(mmsg["id"]))
                if mi == 0:
                    sent_first = mmsg
            if failed_post:
                # 평문 폴백 전에 이미 전송한 조각을 되돌린다.
                # #7: 이어지는 조각(continuation)을 지운다. 하나라도 못 지우면, 버튼·추적이 실릴
                # 첫 메시지는 **남겨** 둔다(고아가 된 버튼 없는 조각만 남는 상황 방지). 모두 지울 수
                # 있으면 첫 메시지까지 지우고 평문으로 폴백한다.
                #
                # 2차리뷰 Major1(순서 보존): 이어 조각을 **뒤에서부터** 지우고 첫 실패에서 멈춘다.
                # 이러면 살아남는 조각은 항상 연속 접두(sent_ids[0..k])이고, 재전송 대상은 연속
                # 접미(messages[k+1:])가 되어, 지운 조각을 나중에 다시 붙여도 원래 순서가 유지된다.
                # (앞에서부터 지우고 일부만 실패하면 살아남은 조각과 재전송 조각이 뒤섞여 순서가 깨졌다.)
                first_id = sent_ids[0] if sent_ids else None
                survivors = list(sent_ids)          # 아직 지우지 않은 상태(전부 살아있음)에서 시작
                deleted_from = len(sent_ids)        # 이 인덱스부터는 지워져 재전송 필요(없으면 len)
                for idx in range(len(sent_ids) - 1, 0, -1):  # m_{last} → m1 (m0 은 마지막에 별도 처리)
                    mid = sent_ids[idx]
                    dcode, _ = api("DELETE", f"/channels/{target_ch}/messages/{mid}")
                    if dcode not in (200, 204, 404):
                        # 이 조각 삭제 실패 → 여기서 멈춘다. 이 조각과 그 앞은 전부 살아남는다.
                        deleted_from = idx + 1
                        survivors = sent_ids[:idx + 1]
                        break
                    deleted_from = idx
                    survivors = sent_ids[:idx]
                # 재전송 대상 = 지워진 이어 조각 + 애초에 못 올린 조각(연속 접미). 순서 유지.
                unsent_chunks = messages[deleted_from:] if deleted_from < len(messages) else []
                if len(survivors) > 1:
                    # 이어 조각 일부가 살아남았다(첫 메시지 + 이어 조각) → 첫 메시지를 보존해
                    # 버튼·추적을 살리고, 지워진/미전송 조각만 다음 폴에 이어 붙인다.
                    print(f"partial result retained {tid}: messages={survivors}; no plaintext fallback", flush=True)
                    retained = True
                    sent_ids = survivors
                    sent_first = {"id": survivors[0]}
                    messages = []
                    partial = {"unsent": unsent_chunks}
                elif survivors:
                    # 이어 조각은 모두 지웠고 첫 메시지만 남았다 → 첫 메시지도 지워 평문 폴백 시도.
                    if first_id:
                        dcode, _ = api("DELETE", f"/channels/{target_ch}/messages/{first_id}")
                        if dcode not in (200, 204, 404):
                            # 첫 메시지가 안 지워졌다 → 그것을 추적으로 유지(버튼은 이후 부착).
                            print(f"partial result retained {tid}: messages={[first_id]}; no plaintext fallback", flush=True)
                            retained = True
                            sent_ids = [first_id]
                            sent_first = {"id": first_id}
                            messages = []
                            partial = {"unsent": unsent_chunks}
                    if not retained:
                        messages = None
                        sent_first = None
                else:
                    # 첫 메시지도 못 올렸다(이상 상태) → 평문 폴백.
                    messages = None
                    sent_first = None

        # 평문 폴백은 **영구적 embed 거부**(4xx·빌드 실패)일 때만 쓴다. 일시 실패(429/5xx)로
        # 조각을 모두 되돌린 경우엔 평문(1700자 잘림)으로 대체하지 않고 다음 폴에서 embed
        # 전체를 다시 전달한다(#4). 그래야 오프셋이 잘린 내용 위로 전진하지 않는다.
        if not messages and not retained and not retryable:
            content = _result_plaintext_fallback(tid, status, summary, matched_key, is_suffix,
                                                 detail=detail)
            payload = {"content": content[:1900], "allowed_mentions": {"parse": []}}
            if ref:
                payload["message_reference"] = ref
            code, msg, rl = _post_with_retry(f"/channels/{target_ch}/messages", payload)
            print(f"replied result {tid} -> {code} (thread {target_ch}, plaintext fallback)", flush=True)
            if code in (200, 201) and isinstance(msg, dict) and msg.get("id"):
                sent_first = msg
                sent_ids = [str(msg["id"])]
            else:
                sent_first = None
                sent_ids = []
                retryable = retryable or rl or code == 429 or (isinstance(code, int) and code >= 500)

        # 일시적 실패(레이트리밋·5xx)로 아무것도 못 남겼으면 오프셋을 전진시키지 않고
        # 다음 폴에서 재시도한다(조용한 유실 방지, #4). 영구 실패(4xx 등)는 전진한다.
        if sent_first is None and retryable:
            print(f"result {tid}: delivery deferred (transient failure), will retry next poll", flush=True)
            # #5: 이 파티션은 여기서 멈춘다 — 뒤 레코드가 오프셋을 전진시키지 않게.
            halted_parts.add(part)
            save_state(state)
            continue

        if sent_first is not None:
            if isinstance(sent_first, dict) and sent_first.get("id"):
                # 원장에 전달 완료를 표시한다(재생 시 delivered_at IS NULL 만 다시 보냄).
                _ledger_mark_delivered(part, rec.get("offset", 0), target_ch, str(sent_first["id"]))
                rm = {"channel_id": target_ch, "message_id": sent_first["id"],
                      "message_ids": sent_ids or [str(sent_first["id"])],
                      "created_at": int(time.time())}
                if is_result_thread:
                    rm["thread_id"] = target_ch
                if components:
                    rm["button_components"] = components
                # 버튼 custom_id 로 키를 잡는다 → 클릭 핸들러가 정확히 찾는다(#5/#6).
                state.setdefault("result_msgs", {})[button_cid] = rm
                save_state(state)
                # #5: 확인 버튼은 **모든 조각이 전달된 뒤에만** 붙인다. partial(미전송 조각이 남음)이면
                # 버튼을 붙이지 않는다 — 아직 안 올라간 조각이 있는데 버튼을 달면, 클릭 시 첫 메시지만
                # 지워지고 남은 조각은 추적 밖에 남는다. 버튼은 _retry_pending_results 가 마지막
                # 조각까지 배달한 뒤 추적을 완성하고 붙인다. 첫 시도 완료(partial is None)는 여기서
                # save-before-PATCH 순서 그대로 붙인다.
                if components and partial is None:
                    pcode, _ = api("PATCH", f"/channels/{target_ch}/messages/{sent_first['id']}",
                                   {"components": components})
                    print(f"result confirm button attached {tid} -> {pcode}", flush=True)
                    if pcode not in (200, 201, 204):
                        # #8(minor): 버튼 부착 실패(429/5xx) → pending 표시, 다음 폴에서 재부착.
                        # 결과 메시지는 이미 올라갔으니 재게시하지 않고 버튼만 다시 붙인다.
                        rm["button_pending"] = True
                        save_state(state)
                    else:
                        rm.pop("button_pending", None)
            if partial is not None:
                # #7: 일부 조각만 전달됐다 → 결과를 '답장 완료'로 표시하지 않고 오프셋도 전진시키지
                # 않는다. 미전송 조각을 durable 하게 저장해 다음 폴에서 이어 붙인다(전문 평문 재전송 금지).
                partial.update({
                    "part": part, "nxt": nxt, "key": key,
                    "channel_id": target_ch, "button_cid": button_cid,
                    "sent_ids": list(sent_ids),
                    "created_at": int(time.time()),
                })
                # #6: 대상이 질문 스레드면 답변 전이라도 그 스레드 id 를 저장한다. 답변이 부분
                # 전달 뒤에 와도 재시도 완료 시 정상 마무리(cleanup_due·result_pending)를 할 수 있다.
                # answered 여부 검사는 재시도 완료(_retry_pending_results)에서 그대로 유지한다.
                if thread_q_meta is not None:
                    partial["q_thread_id"] = target_ch
                state.setdefault("pending_result_deliveries", {})[button_cid] = partial
                halted_parts.add(part)
                save_state(state)
                print(f"partial result pending {tid}: sent={sent_ids}, "
                      f"unsent={len(partial.get('unsent') or [])} chunks — resume next poll", flush=True)
                continue
            replied.append(key)
            state["replied_results"] = replied[-500:]
            # 결과 스레드(일반 요청)면 부모 채널에 포인터 한 줄을 남긴다.
            # 폴백(orphan) 스레드는 같은 스레드에 포인터를 한 번만 남긴다(여러 결과 중복 방지).
            if is_result_thread and parent_ch and parent_ch != target_ch:
                if is_orphan:
                    posted = state.setdefault("orphan_pointer_posted", [])
                    if target_ch not in posted:
                        _post_pointer(state, parent_ch, matched_key, target_ch, status_key, title)
                        posted.append(target_ch)
                        state["orphan_pointer_posted"] = posted[-500:]
                        save_state(state)
                else:
                    _post_pointer(state, parent_ch, matched_key, target_ch, status_key, title)
            # 결과 payload 에 결정이 있으면 각각 별도 스레드로 올린다(부모 요약에 섞지 않음).
            try:
                _emit_result_decisions(state, matched_key, res)
            except Exception:
                traceback.print_exc()
            # 스레드는 **지우지 않는다**. 결과를 올린 직후엔 열어 두고, THREAD_CLEANUP_SECS
            # 뒤 cleanup_threads 가 **아카이브(접기)** 한다(삭제 아님). 승관님이 나중에
            # 열어볼 수 있어야 하므로 DELETE 는 쓰지 않는다.
            if thread_q_meta is not None and thread_q_meta.get("answered"):
                thread_q_meta["result_pending"] = False
                thread_q_meta.pop("hold_until", None)
                thread_q_meta["cleanup_due"] = int(time.time()) + THREAD_CLEANUP_SECS
            # 결과 스레드는 바로 접지 않는다. 24h 스윕(sweep_channel)이 **아카이브**로 접는다
            # (삭제 아님) — 승관님이 그때까지 열어볼 수 있게.
        offs[part] = nxt
        save_state(state)


def _retry_pending_results(state: dict) -> None:
    """이전 폴에서 일부 조각만 전달돼 미뤄 둔 결과(pending_result_deliveries)를 이어 붙인다(#7).

    - 이미 스레드에 올라간 앞 조각은 그대로 두고, **미전송 조각만** 이어서 POST 한다.
      (앞 조각이 스레드에 있으므로 평문으로 전문을 다시 보내지 않는다.)
    - 모든 조각이 배달되면 그제야 replied_results 에 표시하고 오프셋을 전진시킨다.
    - 도중 실패(429/5xx)하면 pending 을 유지하고 다음 폴로 미룬다.
    """
    pend = state.get("pending_result_deliveries") or {}
    if not pend:
        return
    offs = state.setdefault("result_offsets", {})
    replied = state.setdefault("replied_results", [])
    for button_cid, rec in list(pend.items()):
        part = str(rec.get("part"))
        ch = rec.get("channel_id")
        key = rec.get("key")
        unsent = list(rec.get("unsent") or [])
        if not ch or not unsent:
            # 보낼 조각이 없으면(이상 상태) pending 만 정리하고 오프셋을 전진시킨다.
            pend.pop(button_cid, None)
            if part and rec.get("nxt") is not None:
                offs[part] = rec["nxt"]
            save_state(state)
            continue
        still_unsent: list[list[dict]] = []
        failed = False
        failed_code = None
        for idx, embeds in enumerate(unsent):
            payload = {"embeds": embeds, "allowed_mentions": {"parse": []}}
            mcode, mmsg, rl = _post_with_retry(f"/channels/{ch}/messages", payload)
            print(f"retry result chunk {key} -> {mcode} (thread {ch})", flush=True)
            if mcode not in (200, 201) or not isinstance(mmsg, dict) or not mmsg.get("id"):
                failed = True
                failed_code = mcode
                still_unsent = unsent[idx:]  # 이 조각부터 다시
                break
            rec.setdefault("sent_ids", []).append(str(mmsg["id"]))
        if failed:
            # #7: 목적지 소실(404 등) 같은 **영구 실패**는 pending 을 무한 보류하면 그 파티션의
            # 뒤 결과가 영원히 막힌다. 영구 실패로 판정되면 미전달을 terminal 로 기록하고
            # 파티션을 해제한다(답장 완료로는 표시하지 않고 오프셋만 전진). 일시 실패(429/5xx)는
            # pending 을 유지해 다음 폴에서 재시도한다.
            permanent = (isinstance(failed_code, int) and 400 <= failed_code < 500
                         and failed_code != 429)
            if permanent:
                pend.pop(button_cid, None)
                if part and rec.get("nxt") is not None:
                    offs[part] = rec["nxt"]
                save_state(state)
                print(f"partial result terminal {key}: permanent failure {failed_code} "
                      f"(destination gone) — partition released, not marked delivered", flush=True)
                continue
            rec["unsent"] = still_unsent
            pend[button_cid] = rec
            save_state(state)
            continue
        # 모든 조각 배달 완료 → 추적 갱신, 답장 완료 표시, 오프셋 전진.
        rm = (state.get("result_msgs") or {}).get(button_cid)
        if rm is not None:
            rm["message_ids"] = list(rec.get("sent_ids") or rm.get("message_ids") or [])
        # #5: partial 동안 버튼을 붙이지 않았으므로, 이제 모든 조각이 배달됐으니 추적을 완성한
        # 뒤 첫 메시지에 확인 버튼을 붙인다(save-before-PATCH 유지). 실패하면 button_pending.
        comps = rm.get("button_components") if rm is not None else None
        if rm is not None and comps and rm.get("message_id") and not rm.get("button_pending"):
            pcode, _ = api("PATCH", f"/channels/{ch}/messages/{rm['message_id']}",
                           {"components": comps})
            print(f"retry result confirm button attached {key} -> {pcode}", flush=True)
            if pcode not in (200, 201, 204):
                rm["button_pending"] = True
        pend.pop(button_cid, None)
        if key and key not in replied:
            replied.append(key)
            state["replied_results"] = replied[-500:]
        if part and rec.get("nxt") is not None:
            offs[part] = rec["nxt"]
        # 2차리뷰 Minor1: 질문 스레드 답장이었으면 재시도 완료 시 질문 수명을 정상 마무리한다
        # (정상 경로의 cleanup_due 설정·result_pending 해제·hold_until 제거와 동일).
        q_tid = rec.get("q_thread_id")
        if q_tid:
            for q in (state.get("questions") or {}).values():
                if str(q.get("thread_id")) == str(q_tid) and q.get("answered"):
                    q["cleanup_due"] = int(time.time()) + THREAD_CLEANUP_SECS
                    q["result_pending"] = False
                    q.pop("hold_until", None)
                    break
        save_state(state)
        print(f"partial result completed {key}: all chunks delivered", flush=True)


def _retry_pending_buttons(state: dict) -> None:
    """버튼 부착 PATCH 가 실패해 pending 으로 남은 결과 메시지에 확인 버튼을 다시 붙인다(#8 minor).

    결과 메시지는 이미 게시됐으므로 **재게시하지 않고** 버튼만 재부착한다. 성공하면 pending 을 푼다.
    """
    rms = state.get("result_msgs") or {}
    changed = False
    for button_cid, rm in list(rms.items()):
        if not rm.get("button_pending"):
            continue
        comps = rm.get("button_components")
        ch = rm.get("channel_id")
        mid = rm.get("message_id")
        if not comps or not ch or not mid:
            rm.pop("button_pending", None)
            changed = True
            continue
        pcode, _ = api("PATCH", f"/channels/{ch}/messages/{mid}", {"components": comps})
        print(f"result confirm button reattach {button_cid} -> {pcode}", flush=True)
        if pcode in (200, 201, 204):
            rm.pop("button_pending", None)
            changed = True
        # 실패면 pending 유지 → 다음 폴 재시도
    if changed:
        save_state(state)



MAX_QUESTIONS = 200
# 결과 메시지 추적(result_msgs)은 '확인' 버튼을 눌러야만 pop 되므로 시간 기준으로도 정리한다.
RESULT_MSG_TTL_SECS = 24 * 3600  # 24시간 지난 결과 메시지 추적은 정리(메시지 자체는 sweep 이 처리)

def prune_questions(state: dict) -> None:
    """답이 끝나고 정리된 질문 기록은 최근 것만 남긴다(무한 증가 방지)."""
    qs = state.get("questions") or {}
    if len(qs) <= MAX_QUESTIONS:
        return
    done = sorted(
        ((k, v) for k, v in qs.items()
         if (v.get("answered") or v.get("expired")) and v.get("cleaned")
         and not v.get("cleanup_due")),
        key=lambda kv: kv[1].get("created_at") or 0,
    )
    drop = len(qs) - MAX_QUESTIONS
    for k, _ in done[:max(0, drop)]:
        qs.pop(k, None)


def prune_result_msgs(state: dict) -> None:
    """result_msgs 추적을 시간 기준으로 정리한다(확인 버튼을 안 눌러도 영구 누적되지 않게).
    - created_at 이 RESULT_MSG_TTL_SECS 를 넘긴 항목은 추적에서 뺀다.
    - created_at 이 없는 옛 항목(이 패치 이전 기록)은 추적에 남기되, 개수가 너무 많으면
      오래된 것부터 정리한다. 메시지 삭제는 sweep_parent_channel 이 24h 기준으로 처리한다.
    """
    rms = state.get("result_msgs") or {}
    if not rms:
        return
    now = int(time.time())
    drop = []
    for rid, rm in rms.items():
        created = rm.get("created_at")
        if isinstance(created, (int, float)) and now - int(created) > RESULT_MSG_TTL_SECS:
            drop.append(rid)
    # 안전 상한: 500개를 넘으면 오래된 것부터 정리(created_at 없는 것 우선)
    if len(rms) - len(drop) > 500:
        remain = sorted(
            ((rid, rm) for rid, rm in rms.items() if rid not in drop),
            key=lambda kv: kv[1].get("created_at") or 0,
        )
        extra = (len(rms) - len(drop)) - 500
        drop.extend(rid for rid, _ in remain[:max(0, extra)])
    for rid in drop:
        rms.pop(rid, None)


def normalize_decision(meta: dict, raw: str, index: int | None = None) -> tuple[str, bool, int | None]:
    """자유텍스트 답을 질문의 options label 과 대조해 정규화한다(순수).

    버튼 경로는 **명시적 index** 를 넘긴다 — 이때는 그 index 의 label 을 그대로 쓴다
    (공백 제거 정규화로 다른 옵션에 잘못 매칭되는 일을 막는다. 예: ["A B","AB"] 에서
    두 번째 버튼 → index 1 → "AB"). index 가 없으면(자유서술) 다음 순서로 맞춘다:
      ① 모든 라벨과 **정확 일치**(원문 그대로)
      ② 그다음 공백·대소문자 무시 매칭
    일치하면 그 label 로 정규화하고 matched=True, 아니면 raw 유지 + matched=False.
    반환: (decision, matched, matched_index)
    """
    opts = meta.get("options") or []
    # 버튼 답: 명시적 index 우선 — 그 옵션 label 을 그대로 보존한다.
    if index is not None:
        if 0 <= index < len(opts):
            o = opts[index]
            label = (o.get("label") if isinstance(o, dict) else str(o)) or ""
            label = label.strip()
            if label:
                return label, True, index
        return (raw or "").strip(), False, None

    text = (raw or "").strip()

    def label_of(o) -> str:
        return ((o.get("label") if isinstance(o, dict) else str(o)) or "").strip()

    # ① 정확 일치(원문 그대로) 먼저 — "AB" 가 "A B" 에 먼저 매칭되지 않게.
    for i, o in enumerate(opts):
        label = label_of(o)
        if label and text == label:
            return label, True, i
    # ② 공백·대소문자 무시 매칭.
    def canon(s: str) -> str:
        return re.sub(r"\s+", "", s or "").lower()

    for i, o in enumerate(opts):
        label = label_of(o)
        if label and canon(text) == canon(label):
            return label, True, i
    # 'label: note' 형태(option_labels)로 붙여 쓴 경우도 label 로 되돌린다.
    for i, lab in enumerate(option_labels(opts)):
        if text and text == lab:
            return lab, True, i
    return text, False, None


def mark_answered(rid: str, decision: str, note: str, state: dict,
                  index: int | None = None) -> tuple[str, bool, int | None]:
    meta = state["questions"].get(rid)
    if not meta or meta.get("answered"):
        return (decision, False, None)
    # 버튼 답은 index 를 그대로 보존, 자유서술 답만 label 로 정규화한다(버튼 경로와 같은 결과).
    decision, matched, matched_idx = normalize_decision(meta, decision, index=index)
    # 표시용 라벨(한글)을 버스 값(영어 code)으로 정규화한다. 매핑에 없는 값(사용자 원문)은 그대로 둔다.
    decision = vocab.normalize_decision(decision)
    meta["decision"] = decision
    meta["decision_matched"] = matched
    if matched_idx is not None:
        meta["decision_option_index"] = matched_idx
    else:
        meta.pop("decision_option_index", None)
    # 스레드 수명: 결과 답장을 받을 때까지 보관한다.
    # 답 직후 바로 cleanup_due 를 잡으면, 결과가 5분보다 늦게 도착할 때 스레드가 이미 지워져
    # 결과 답장이 유실된다. 그래서 답 시점엔 result_pending 만 세우고, cleanup_due 는
    # 결과 답장이 스레드에 붙는 순간(_reply_result_sync)에 잡는다.
    # 결과가 끝내 안 오는 경우를 대비해 hold_until(최대 보관)을 둔다 → 넘으면 그냥 정리.
    meta["result_pending"] = True
    meta["hold_until"] = int(time.time()) + THREAD_RESULT_HOLD_MAX_SECS
    meta.pop("cleanup_due", None)
    # answered 는 **마지막에** 세운다. cleanup_threads 는 워커 스레드에서 돌아 mark_answered 와
    # 동시에 실행될 수 있다. answered 를 먼저 세우면, hold 필드가 아직 안 보이는 사이 cleanup 이
    # 답변으로 읽고 스레드를 지울 수 있다(그 뒤 hold 는 이미 나간 DELETE 를 못 막는다).
    # hold 필드를 먼저 다 채운 뒤 answered 를 세우면 cleanup 이 답변을 볼 때 hold 가 이미 보인다.
    meta["answered"] = True
    save_state(state)
    produce(ANS_TOPIC, {
        "task_id": meta.get("task_id"),
        "decision": decision,
        # 자유서술 답이 options label 과 일치했는지(버튼 답은 항상 True). 소비 측이
        # label 매칭에 기대지 않고 raw 도 볼 수 있게 note 와 함께 남긴다.
        "matched": matched,
        "note": note[:200],
        "question_no": meta.get("num"),
        "message_id": meta.get("message_id"),
        "source": "discord",
        # (B) 답 뒤 스냅샷: 게시 시점에 저장해 둔 컨텍스트(v2 필드)를 그대로 싣는다.
        "context": meta.get("context") or {},
    })
    api("PATCH", f"/channels/{meta['channel_id']}/messages/{meta['message_id']}",
        {"content": answered_content(meta, decision), "components": []})
    # 스레드는 결과 답장을 받을 때까지 보관(archive). 폴링이 cleanup_due/hold_until 지나면 삭제한다.
    tid = meta.get("thread_id")
    if tid:
        api("PATCH", f"/channels/{tid}", {"archived": True})
    print(f"answered {rid}: {decision} (결과 답장 대기, 최대 {THREAD_RESULT_HOLD_MAX_SECS}s 보관)", flush=True)
    return (decision, matched, matched_idx)


def _append_overdue(rec: dict) -> None:
    """state/decision_overdue.jsonl 에 재알림·만료·자동적용 이력을 한 줄씩 남긴다."""
    try:
        os.makedirs(os.path.dirname(OVERDUE_PATH), exist_ok=True)
        with open(OVERDUE_PATH, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        traceback.print_exc()


def _thread_alive(tid: str | None) -> bool | None:
    """스레드가 살아있는지 확인한다. 확인 불가면 None(재알림 보류 아님, 그냥 시도)."""
    if not tid:
        return False
    code, ch = api("GET", f"/channels/{tid}")
    if code == 200 and isinstance(ch, dict):
        return True
    if code in (403, 404):
        return False
    return None


def process_decision_lifecycle(state: dict, now: float | None = None) -> int:
    """마감 지난 미답 질문을 재알림하고, 다 소진하면 기본값을 적용한다.

    순수 판정은 dl.next_action 이 한다. 여기서는 디스코드 호출·상태 저장·발행만.
    반환: 이번 회차에 상태가 바뀐 질문 수.
    """
    if now is None:
        now = time.time()
    qs = state.get("questions") or {}
    changed = 0
    for rid, meta in list(qs.items()):
        try:
            if meta.get("answered") or meta.get("cleaned"):
                continue
            act = dl.next_action(meta, now, thread_alive=None)
            kind = act.get("action")
            if kind == "none":
                continue

            if kind == "remind":
                alive = _thread_alive(meta.get("thread_id"))
                if alive is False:
                    # 스레드가 이미 삭제됨 → 재알림하지 않고 expire 처리(404 회피).
                    act = {"action": "expire"}
                    kind = "expire"
                else:
                    n = act["n"]
                    code, _ = api("POST", f"/channels/{meta['thread_id']}/messages",
                                  {"content": dl.reminder_text(n),
                                   "allowed_mentions": {"users": [USER_ID]}})
                    if code not in (200, 201):
                        print(f"reminder post failed {rid} #{n} -> {code}", flush=True)
                        if code == 404:
                            act = {"action": "expire"}
                            kind = "expire"
                        else:
                            continue  # 일시 오류: 상태 바꾸지 않고 다음 폴에서 재시도
                    else:
                        lc = dl.lifecycle_of(meta, now)
                        lc["reminders_sent"] = n
                        lc["last_reminder_at"] = int(now)
                        meta["lifecycle"] = lc
                        _append_overdue({"ts": int(now), "rid": rid, "task_id": meta.get("task_id"),
                                         "event": "remind", "n": n,
                                         "title": meta.get("title"), "num": meta.get("num")})
                        save_state(state)
                        changed += 1
                        print(f"reminded {rid} ({n}/{dl.MAX_REMINDERS})", flush=True)
                        continue

            if kind == "expire":
                lc = dl.lifecycle_of(meta, now)
                lc["expired"] = True
                lc["finalized"] = True
                meta["lifecycle"] = lc
                meta["expired"] = True
                meta["cleaned"] = True  # 스레드가 이미 없으니 정리할 것도 없다
                _append_overdue({"ts": int(now), "rid": rid, "task_id": meta.get("task_id"),
                                 "event": "expired", "reason": "thread gone",
                                 "title": meta.get("title"), "num": meta.get("num")})
                save_state(state)
                changed += 1
                print(f"expired {rid} (thread gone)", flush=True)
                continue

            if kind == "finalize":
                applied = act["apply"]
                auto = bool(act.get("auto"))
                decision = dl.apply_label(applied, meta)
                lc = dl.lifecycle_of(meta, now)
                lc["finalized"] = True
                lc["auto_applied"] = applied if auto else "hold"
                meta["lifecycle"] = lc
                # hold 는 사용자 몫으로 남긴다(답으로 확정하지 않음) — 스레드·버튼 유지.
                if applied == "hold":
                    meta["held"] = True
                    _append_overdue({"ts": int(now), "rid": rid, "task_id": meta.get("task_id"),
                                     "event": "hold", "irreversible": act.get("irreversible"),
                                     "auto_blocked": auto,
                                     "title": meta.get("title"), "num": meta.get("num")})
                    save_state(state)
                    changed += 1
                    print(f"held {rid} (if_no_decision=hold / irreversible)", flush=True)
                    continue
                # proceed / abort → decisions 토픽에 auto 표기로 발행하고 질문을 닫는다.
                meta["answered"] = True
                meta["decision"] = decision
                meta["cleanup_due"] = int(now) + THREAD_CLEANUP_SECS
                save_state(state)
                produce(ANS_TOPIC, {
                    "task_id": meta.get("task_id"),
                    "decision": decision,
                    "note": f"auto:if_no_decision ({applied})",
                    "question_no": meta.get("num"),
                    "message_id": meta.get("message_id"),
                    "source": "auto:if_no_decision",
                    "context": meta.get("context") or {},
                })
                api("PATCH", f"/channels/{meta['channel_id']}/messages/{meta['message_id']}",
                    {"content": f"⏰ 마감이 지나 **{vocab.display_auto_decision(decision)}** 으로 처리했습니다. "
                                f"(질문 #{meta.get('num')})", "components": []})
                tid = meta.get("thread_id")
                if tid:
                    api("PATCH", f"/channels/{tid}", {"archived": True})
                _append_overdue({"ts": int(now), "rid": rid, "task_id": meta.get("task_id"),
                                 "event": "auto_applied", "apply": applied,
                                 "title": meta.get("title"), "num": meta.get("num")})
                changed += 1
                print(f"auto-applied {rid}: {applied} ({decision})", flush=True)
                continue
        except Exception:
            traceback.print_exc()
            continue
    return changed


def delete_thread_and_anchor(state: dict, tid: str, parent_id: str | None = None) -> int:
    """스레드를 지우고, 그 앵커(스타터) 메시지도 채널에서 지운다.
    Discord 는 스레드를 지워도 스타터 메시지를 채널에 남긴다(앵커 id == 스레드 id, type 18).
    200/204=삭제, 404=이미 없음 → 모두 정리 완료로 본다.
    """
    code, _ = api("DELETE", f"/channels/{tid}")
    print(f"cleanup thread {tid} -> {code}", flush=True)
    # 앵커 메시지: parent 채널에서 thread_id 와 같은 id 의 메시지를 지운다.
    pid = parent_id or (state.get("questions", {}).get(tid, {}) or {}).get("parent_id") \
        or state.get("channel_id")
    mcode = None
    if pid:
        mcode, _ = api("DELETE", f"/channels/{pid}/messages/{tid}")
        print(f"cleanup anchor {tid} in {pid} -> {mcode}", flush=True)
    ok = code in (200, 204, 404) and (mcode in (200, 204, 404, None))
    return 0 if ok else -1


def cleanup_threads(state: dict) -> None:
    """답한 질문 스레드를 정리한다. 상태 파일 기반이라 재시작에도 이어진다.

    정리 시점:
      - result_pending 이면 결과 답장을 기다린다. hold_until 이 지나기 전에는 지우지 않는다
        (결과가 늦게 와도 스레드에 답장이 붙을 수 있게). hold_until 이 지나면 그냥 정리.
      - 결과 답장이 붙으면 _reply_result_sync 가 cleanup_due 를 잡고 result_pending 을 내린다.
        cleanup_due 가 지나면 정리한다.
    """
    now = int(time.time())
    qs = state.get("questions") or {}
    changed = False
    for rid, meta in list(qs.items()):
        if not meta.get("answered") or meta.get("cleaned"):
            continue
        if meta.get("result_pending"):
            hold = meta.get("hold_until")
            if hold is not None and int(hold) > now:
                continue  # 결과 답장 대기 중(최대 보관 안) → 지우지 않는다
            # hold_until 지남 → 결과가 안 와도 정리(스레드가 영구히 남지 않게)
        else:
            due = meta.get("cleanup_due")
            if due is None or int(due) > now:
                continue
        tid = meta.get("thread_id")
        if tid:
            # 스레드는 삭제하지 않고 아카이브(접기)만 한다 — 승관님이 나중에 열어볼 수 있게.
            ok = archive_thread(state, tid)
            if ok:
                meta["cleaned"] = True
                meta["archived"] = True
                meta.pop("cleanup_due", None)
                meta.pop("result_pending", None)
                meta.pop("hold_until", None)
                changed = True
        else:
            # 스레드가 없던 옛 질문: 폼 메시지(앵커)라도 지운다
            code, _ = api("DELETE", f"/channels/{meta['channel_id']}/messages/{meta['message_id']}")
            print(f"cleanup anchor-only {meta['message_id']} ({rid}) -> {code}", flush=True)
            if code in (200, 204, 404):
                meta["cleaned"] = True
                meta.pop("cleanup_due", None)
                meta.pop("result_pending", None)
                meta.pop("hold_until", None)
                changed = True
    if changed:
        save_state(state)


def sweep_parent_channel(state: dict, bot_id: str | None, force: bool = False) -> None:
    """q-keyring 부모 채널의 봇 잡글(접수 안내·결과 답장·고아 스레드 앵커 등)을 청소한다.
    - 사용자 글과 **다른 시스템 스레드/메시지는 절대 건드리지 않는다**(화이트리스트로 우리 것만).
    - 정리 대상: ① 우리 봇 메시지 중 questions·requests·result_msgs 에 없는 것,
      ② Q\\d{6}·Q999999·Q8888xx 같은 테스트/질문 접두 봇 앵커.
    - CHANNEL_KEEP_SECS(24h) 지난 것만(force=True 면 나이 무시), 한 번에 최대 SWEEP_MAX_DELETE.
    - last_channel_sweep 를 상태 파일에 저장 → 재시작에도 이어진다.
    """
    ch = state.get("channel_id")
    if not ch or not bot_id:
        return
    now = int(time.time())
    last = int(state.get("last_channel_sweep") or 0)
    if not force and now - last < CHANNEL_SWEEP_INTERVAL:
        return
    # 보존 집합: 진행 중 요청 원문, 추적 중인 질문/결과 메시지
    keep_msgs: set[str] = set()
    for meta in (state.get("requests") or {}).values():
        if meta.get("message_id"):
            keep_msgs.add(str(meta["message_id"]))
    for meta in (state.get("questions") or {}).values():
        # 정리 완료(cleaned)된 질문의 앵커는 보존하지 않는다 — 고아 앵커가 남는 원인.
        if meta.get("cleaned"):
            continue
        if meta.get("message_id"):
            keep_msgs.add(str(meta["message_id"]))
        if meta.get("thread_id"):
            keep_msgs.add(str(meta["thread_id"]))  # 앵커 id == thread id
    for rm in (state.get("result_msgs") or {}).values():
        if rm.get("message_id"):
            keep_msgs.add(str(rm["message_id"]))
        for mid in rm.get("message_ids") or []:
            keep_msgs.add(str(mid))
        if rm.get("thread_id"):
            keep_msgs.add(str(rm["thread_id"]))
    # 브리지가 모르는 task 의 폴백 스레드(orphan)도 앵커(스레드 스타터)를 보존한다.
    for th in (state.get("orphan_threads") or {}).values():
        keep_msgs.add(str(th))
    # 우리 것(다른 시스템 제외) — 다른 시스템 스레드 id 는 상태에 없으므로 keep 에 안 들어가지만,
    # 화이트리스트로 우리가 만든 흔적(Q접두·접수·결과)만 지운다.
    OUR_MARK = re.compile(r"^(Q\d{6}|Q999999|Q8888\d{2}|✅ \*\*요청 처리 결과\*\*|접수했습니다\.|결과 )")
    code, msgs = api("GET", f"/channels/{ch}/messages?limit=100")
    if code != 200 or not isinstance(msgs, list):
        return
    deleted = 0
    for m in msgs:
        if deleted >= SWEEP_MAX_DELETE:
            break
        a = m.get("author") or {}
        if not a.get("bot") or str(a.get("id")) != str(bot_id):
            continue  # 우리 봇 메시지만
        mid = str(m.get("id"))
        if mid in keep_msgs:
            continue
        content = (m.get("content") or "")
        # 우리 흔적으로 보이는 것만(다른 시스템 봇 메시지 보호). type 18 = 스레드 스타터.
        # 결과 embed 는 content 가 비어 있으므로 footer 로 우리 것임을 식별한다.
        embeds = m.get("embeds") or []
        is_our_embed = any(
            ((e.get("footer") or {}).get("text") or "") == RESULT_FOOTER_TEXT
            for e in embeds if isinstance(e, dict)
        )
        if not (m.get("type") == 18 or OUR_MARK.match(content) or is_our_embed):
            continue
        if m.get("type") == 18:
            # 스레드 스타터(앵커) 메시지. 스레드는 지우지 않고 아카이브만 하므로, 앵커를 지우면
            # 채널에서 그 스레드로 들어갈 입구가 사라진다. 스레드가 정말 없는(404) 고아 앵커만
            # 지운다.
            tcode, _ = api("GET", f"/channels/{mid}")
            if tcode != 404:
                continue
        try:
            created_ms = (int(mid) >> 22) + 1420070400000
        except Exception:
            continue
        if not force and now - created_ms / 1000 < CHANNEL_KEEP_SECS:
            continue  # 최근 24h 보존
        dcode, _ = api("DELETE", f"/channels/{ch}/messages/{mid}")
        print(f"channel sweep delete {mid} -> {dcode} :: {content[:36]}", flush=True)
        if dcode in (200, 204, 404):
            deleted += 1
        time.sleep(0.3)  # 레이트리밋 완화
    state["last_channel_sweep"] = now
    save_state(state)
    print(f"channel sweep: deleted {deleted} old bot msgs", flush=True)
    # 결과 스레드도 24h 규칙으로 정리(확인 버튼 안 누른 것). 앵커 메시지도 함께 지운다.
    # 단, 그 스레드에 **최근(24h 이내) 올라온 결과가 있으면** 보류한다(#7).
    # 오래된 결과 스레드를 재사용해 후속 결과를 붙인 경우, 스레드 생성시각만 보면
    # 방금 올린 결과까지 함께 지워지므로, result_msgs 의 마지막 post 시각을 함께 본다.
    last_post_by_thread = {}
    for rm in (state.get("result_msgs") or {}).values():
        th = rm.get("thread_id")
        if th:
            last_post_by_thread[th] = max(last_post_by_thread.get(th, 0), int(rm.get("created_at") or 0))
    rthreads = state.get("result_threads") or {}
    for tid, th in list(rthreads.items()):
        try:
            created_ms = (int(th) >> 22) + 1420070400000
        except Exception:
            continue
        if not force:
            if now - created_ms / 1000 < CHANNEL_KEEP_SECS:
                continue
            # 최근 결과가 이 스레드에 있으면 그 결과의 24h 창이 끝날 때까지 보류.
            last_post = last_post_by_thread.get(th, 0)
            if last_post and now - last_post < CHANNEL_KEEP_SECS:
                continue
        archive_thread(state, th)
        print(f"result thread sweep {tid} ({th}) archived (kept)", flush=True)
        rthreads.pop(tid, None)
    state["result_threads"] = rthreads
    save_state(state)

    # 폴백(orphan) 결과 스레드도 같은 24h 규칙으로 아카이브(삭제 아님).
    othreads = state.get("orphan_threads") or {}
    for tid, th in list(othreads.items()):
        try:
            created_ms = (int(th) >> 22) + 1420070400000
        except Exception:
            continue
        if not force:
            if now - created_ms / 1000 < CHANNEL_KEEP_SECS:
                continue
            last_post = last_post_by_thread.get(th, 0)
            if last_post and now - last_post < CHANNEL_KEEP_SECS:
                continue
        archive_thread(state, th)
        print(f"orphan result thread sweep {tid} ({th}) archived (kept)", flush=True)
        othreads.pop(tid, None)
    state["orphan_threads"] = othreads
    save_state(state)

    # 고아 스레드 정리: 우리 부모 채널(ch) 소속 활성 스레드 중 questions 에 없는 것.
    # 다른 parent_id 는 화이트리스트로 명시적 제외 — 절대 건드리지 않는다.
    sweep_orphan_threads(state, ch, force=force)


def sweep_orphan_threads(state: dict, ch: str, force: bool = False) -> None:
    """parent 가 우리 q-keyring 채널인 활성 스레드 중 questions/result_threads 에 없는 것을 정리.
    다른 시스템 parent 는 건드리지 않는다(화이트리스트: ch 만).
    """
    guild = GUILD or state.get("guild_id")
    if not guild:
        return
    code, data = api("GET", f"/guilds/{guild}/threads/active")
    if code != 200 or not isinstance(data, dict):
        return
    threads = data.get("threads") or []
    known = set()
    cleaned_q: dict[str, str] = {}
    for rid, meta in (state.get("questions") or {}).items():
        if not meta.get("thread_id"):
            continue
        tid = str(meta["thread_id"])
        if meta.get("cleaned"):
            # 이미 정리(아카이브)한 질문 스레드. 늦은 답장·다른 스크립트의 게시 등으로 Discord 가
            # 다시 열어(unarchive) 버리면 cleanup_threads 는 cleaned 를 보고 건너뛰므로 영영
            # 열린 채 남는다(2026-12-19 승관님 "스레드 완료했으면 좀 닫지?"). 활성으로 보이면
            # 다시 접는다.
            cleaned_q[tid] = rid
        else:
            known.add(tid)
    for th in (state.get("result_threads") or {}).values():
        known.add(str(th))
    for th in (state.get("orphan_threads") or {}).values():
        known.add(str(th))
    now = int(time.time())
    removed = 0
    reclosed = 0
    skipped_other = 0
    for t in threads:
        pid = str(t.get("parent_id") or "")
        if pid != str(ch):
            skipped_other += 1
            continue  # 다른 시스템 스레드 — 명시적 제외
        tid = str(t.get("id"))
        if tid in known:
            continue  # 추적 중(미답/진행) 스레드는 보존
        if tid in cleaned_q:
            # 최근(정리 유예 안) 글은 방금 다시 연 것일 수 있으니 그대로 둔다.
            last_id = str(t.get("last_message_id") or tid)
            try:
                last_ms = (int(last_id) >> 22) + 1420070400000
            except Exception:
                last_ms = 0
            if not force and last_ms and now - last_ms / 1000 < THREAD_CLEANUP_SECS:
                continue
            if archive_thread(state, tid):
                reclosed += 1
                print(f"re-archive cleaned question thread {tid} (question {cleaned_q[tid]})", flush=True)
            continue
        try:
            created_ms = (int(tid) >> 22) + 1420070400000
        except Exception:
            continue
        if not force and now - created_ms / 1000 < CHANNEL_KEEP_SECS:
            continue
        archive_thread(state, tid)
        removed += 1
    print(f"orphan thread sweep: archived {removed}, re-archived {reclosed}, "
          f"skipped {skipped_other} other-system", flush=True)


def resolve_index(meta: dict, idx: int) -> str:
    """버튼 답을 decisions 토픽에 실을 **영어 code**(payload 라벨)로 돌려준다."""
    codes = option_codes(meta.get("options") or [])
    if 0 <= idx < len(codes):
        return codes[idx]
    return f"option {idx + 1}"


def ack_result_message(state: dict, cid: str, imsg: dict | None = None) -> None:
    """결과 확인 버튼(`res:`) 처리를 수행한다(순수 로직, 인터랙션 ACK 는 호출부가).

    승관님 2026-12-11: 버튼을 누르면 '처리 → 보여줌 → 정리' 순서여야 한다.
    - 결과 스레드면: 스레드에 "반영했습니다" 확인 글을 **먼저** 남기고, 그 다음 **아카이브**
      (DELETE 아님)한다. 스레드는 지우지 않아 언제든 다시 펼쳐 볼 수 있다.
    - 스레드가 아닌 결과 메시지(옛 경로): 이어지는 조각을 먼저 지우고 마지막에 첫 메시지(버튼)를 지운다.
    - 추적(result_msgs)이 evicted 됐으면 인터랙션에 실린 메시지 정보로 직접 지운다.
    """
    rm = (state.get("result_msgs") or {}).get(cid)
    if rm:
        if rm.get("thread_id"):
            tid = rm["thread_id"]
            # 확인 글을 먼저 게시하되, 게시가 **실패**(429/5xx 등)하면 아카이브하지 않고
            # 추적을 유지한다 — 사용자가 '반영했습니다'를 못 봤는데 접히면 재시도도 안 된다.
            # 이미 확인 글이 올라간 뒤 아카이브만 실패한 경우(ack_confirmed)엔 다시 올리지 않는다.
            if not rm.get("ack_confirmed"):
                pcode, _ = api("POST", f"/channels/{tid}/messages",
                               {"content": "✅ 반영했습니다. 이 스레드는 접어 둘게요 "
                                           "(지우지 않아 언제든 다시 펼쳐 볼 수 있어요).",
                                "allowed_mentions": {"parse": []}})
                print(f"result ack confirm post {tid} -> {pcode}", flush=True)
                if pcode not in (200, 201):
                    print(f"result ack: confirm post failed {pcode}, keep tracking, defer archive", flush=True)
                    save_state(state)
                    return
                rm["ack_confirmed"] = True
                save_state(state)
            if archive_thread(state, tid):
                print(f"result ack archive thread {tid} done (kept, not deleted)", flush=True)
                state.get("result_msgs", {}).pop(cid, None)
            else:
                # 확인 글은 이미 올라갔고 아카이브만 실패 → ack_confirmed 로 다음 클릭에서
                # 중복 확인 글 없이 아카이브만 재시도한다.
                print(f"result ack: archive failed for {tid}, keep tracking for retry", flush=True)
        else:
            # #8: 이어지는 조각을 먼저 지운다. 실패한 id 는 남겨 재시도 가능하게
            # 하고, 모두 지워진 뒤에야 버튼이 실린 첫 메시지를 지운다. 404 는 이미
            # 지워진 것으로 본다(재시도가 끝까지 갈 수 있게).
            first_id = rm.get("message_id")
            ids = rm.get("message_ids") or [first_id]
            failed: list[str] = []
            for mid in ids:
                if mid == first_id:
                    continue
                code, _ = api("DELETE", f"/channels/{rm['channel_id']}/messages/{mid}")
                print(f"result ack delete {mid} -> {code}", flush=True)
                if code not in (200, 204, 404):
                    failed.append(mid)
            if failed:
                rm["message_ids"] = ([first_id] if first_id else []) + failed
                print(f"result ack: kept button, retry needed for {failed}", flush=True)
            else:
                first_ok = True
                if first_id:
                    code, _ = api("DELETE", f"/channels/{rm['channel_id']}/messages/{first_id}")
                    print(f"result ack delete {first_id} -> {code}", flush=True)
                    if code not in (200, 204, 404):
                        first_ok = False
                        rm["message_ids"] = [first_id]
                        print(f"result ack: first message delete failed, retryable {first_id}", flush=True)
                if first_ok:
                    state.get("result_msgs", {}).pop(cid, None)
        save_state(state)
    else:
        # 추적 항목이 evicted 됐어도 버튼은 동작해야 한다(#8).
        imsg = imsg or {}
        mch = imsg.get("channel_id") or (imsg.get("channel") or {}).get("id")
        mid = imsg.get("id")
        if mch and mid:
            code, _ = api("DELETE", f"/channels/{mch}/messages/{mid}")
            print(f"result ack delete (untracked) {mid} -> {code}", flush=True)
        save_state(state)


# ---------------------------------------------------------------- gateway

class Bridge:
    def __init__(self) -> None:
        self.state = load_state()
        self.seq: int | None = None
        self.session_id: str | None = None
        self.bot_id: str | None = None
        _adopt_consumer_offsets(self.state)

    # --- interaction handling
    async def on_interaction(self, d: dict) -> None:
        itype = d.get("type")
        iid, token = d.get("id"), d.get("token")
        data = d.get("data") or {}
        cid = data.get("custom_id") or ""
        # 인터랙션이 실제로 도착했는지부터 남긴다. 이 줄이 없으면 "버튼이 안 먹힌다"가
        # ①이벤트가 게이트웨이 끊김 사이에 유실 ②도착했는데 핸들러 실패 인지 구분이 안 된다.
        print(f"interaction received type={itype} cid={cid[:40]!r}", flush=True)

        if itype == 3:  # MESSAGE_COMPONENT
            # 결과 확인 버튼: 누르면 그 결과 메시지를 지운다.
            if cid.startswith("res:"):
                acode, _ = api_interaction(iid, token, {"type": 6})  # ACK
                if acode not in (200, 204):
                    # ACK 실패 = 디스코드 UI 에 "상호작용 실패"가 뜬다. 원인 추적용 로그.
                    print(f"interaction ACK failed cid={cid} -> {acode}", flush=True)
                ack_result_message(self.state, cid, d.get("message") or {})
                return
            parts = cid.split(":")
            if len(parts) < 3 or parts[0] != "kr":
                return
            kind, rid = parts[1], parts[2]
            meta = self.state["questions"].get(rid)
            if not meta:
                api_interaction(iid, token, {"type": 4, "data": {"content": "이 질문을 찾지 못했습니다.", "flags": 64}})
                return
            if meta.get("answered"):
                api_interaction(iid, token, {"type": 4, "data": {"content": "이미 답한 질문입니다.", "flags": 64}})
                return

            if kind == "ans":
                idx = int(parts[3]) if len(parts) > 3 else 0
                decision = resolve_index(meta, idx)
                api_interaction(iid, token, {"type": 6})
                # 버튼 답은 명시적 index 를 그대로 보존한다(공백 정규화로 다른 옵션에
                # 잘못 매칭되지 않게). resolve_index 가 이미 label 이지만 index 도 넘긴다.
                mark_answered(rid, decision, decision, self.state, index=idx)
                return

            if kind == "free":
                modal = {
                    "type": 9,
                    "data": {
                        "title": f"질문 #{meta.get('num')} 답",
                        "custom_id": f"kr:modal:{rid}",
                        "components": [{
                            "type": 1,
                            "components": [{
                                "type": 4, "custom_id": "answer", "style": 2,
                                "label": "답을 적어 주세요",
                                "min_length": 1, "max_length": 1000, "required": True,
                            }],
                        }],
                    },
                }
                api_interaction(iid, token, modal)
                return

        if itype == 5:  # MODAL_SUBMIT
            parts = cid.split(":")
            if len(parts) < 3 or parts[0] != "kr" or parts[1] != "modal":
                return
            rid = parts[2]
            meta = self.state["questions"].get(rid)
            if not meta:
                api_interaction(iid, token, {"type": 4, "data": {"content": "이 질문을 찾지 못했습니다.", "flags": 64}})
                return
            if meta.get("answered"):
                api_interaction(iid, token, {"type": 4, "data": {"content": "이미 답한 질문입니다.", "flags": 64}})
                return
            text = ""
            for row in (data.get("components") or []):
                for comp in (row.get("components") or []):
                    if comp.get("custom_id") == "answer":
                        text = (comp.get("value") or "").strip()
            if not text:
                api_interaction(iid, token, {"type": 4, "data": {"content": "빈 답은 전달하지 않았습니다.", "flags": 64}})
                return
            api_interaction(iid, token, {"type": 4, "data": {"content": f"전달했습니다: {text[:200]}", "flags": 64}})
            mark_answered(rid, text, text, self.state)

    # --- 요청 입구: q-keyring 채널에 사용자가 쓴 일반 메시지를 작업으로 올린다
    def _thread_rid(self, ch: str) -> str | None:
        """이 채널 id 가 우리가 만든 결정 질문 스레드면 그 request_id(rid)를 돌려준다."""
        for rid, meta in (self.state.get("questions") or {}).items():
            if str(meta.get("thread_id")) == str(ch):
                return rid
        return None

    def _handle_thread_reply(self, ch: str, mid: str, text: str) -> bool:
        """스레드 안 사용자 텍스트를 그 질문의 결정 답으로 처리한다."""
        rid = self._thread_rid(ch)
        if not rid:
            return False
        meta = self.state["questions"].get(rid)
        if not meta or meta.get("answered"):
            return False  # 이미 답한 스레드는 중복 답 방지
        text = (text or "").strip()
        if not text:
            return False
        # 봇의 폼/안내 메시지·리액션 등은 여기 오지 않는다(호출부에서 author.bot 제외).
        decision, matched, _idx = mark_answered(rid, text, text, self.state)
        # 스레드에 짧은 확인: decision == text 면 라벨만, 아니면(정규화로 바뀌었거나
        # 불일치면) 원문도 함께 보여 준다. matched 로 판단하지 않는다 — 라벨 정규화는
        # matched=True 이면서 원문이 다른 경우("공개  산출물"→"공개 산출물")가 있다.
        if decision == text:
            shown = text
        else:
            shown = f"{decision} (원문: {text[:120]})"
        api("POST", f"/channels/{ch}/messages", {
            "content": f"전달했습니다 → **{shown[:200]}** (질문 #{meta.get('num')} 답으로 기록, 결과가 오면 이 스레드에 답장한 뒤 정리합니다.)",
            "allowed_mentions": {"parse": []},
        })
        print(f"thread free-text answer {rid}: {text[:60]}", flush=True)
        return True

    def _thread_parent(self, ch: str) -> str | None:
        """스레드 채널 id → 부모 채널 id. 캐시(state['thread_parents'])를 먼저 본다.
        스레드가 아니거나 확인 실패면 None.
        """
        cache = self.state.setdefault("thread_parents", {})
        if ch in cache:
            return cache[ch] or None
        code, d = api("GET", f"/channels/{ch}")
        if code != 200 or not isinstance(d, dict):
            return None
        parent = d.get("parent_id")
        # 스레드가 아닌 일반 채널은 parent_id 가 없다 → 캐시하지 않고 None.
        if parent is None:
            return None
        cache[ch] = str(parent)
        # 캐시 상한(오래된 것 정리)
        if len(cache) > 500:
            for k in list(cache)[: len(cache) - 500]:
                cache.pop(k, None)
        save_state(self.state)
        return str(parent)

    def _parent_task_for_thread(self, ch: str) -> str | None:
        """스레드 id 로 그 스레드가 속한 부모 요청 task_id 를 찾는다.

        1) 결과 스레드 추적(result_threads: task_id -> thread_id)의 역방향
        2) 요청 원문 메시지에 만든 스레드 → 스레드 id == 원문 메시지 id (Discord 규칙)
        못 찾으면 None.
        """
        for tid, th in (self.state.get("result_threads") or {}).items():
            if str(th) == str(ch):
                return tid
        for th, tid in (self.state.get("orphan_thread_tasks") or {}).items():
            if str(th) == str(ch):
                return tid
        for key, th in (self.state.get("orphan_threads") or {}).items():
            if str(th) == str(ch):
                return _tid_from_rec_key(key)
        for tid, meta in (self.state.get("requests") or {}).items():
            if str(meta.get("message_id")) == str(ch):
                return tid
        return None

    def _ingest_thread(self, ch: str, mid: str, text: str) -> bool:
        """스레드에 이어 쓴 글을 부모 요청의 **후속 지시**로 버스에 올린다.

        부모 task_id 를 못 찾아도 버리지 않는다 — 그 스레드 글 자체를 새 요청으로 올린다.
        후속 task_id 는 `<부모>-followup-<msg_id>` 라, 결과 회수(_resolve_request)가
        부모를 찾아 **같은 스레드에** 결과를 다시 답장한다.
        """
        text = (text or "").strip()
        if not text:
            return False
        seen = self.state.setdefault("seen_messages", [])
        if mid in seen:
            return False
        parent_task = self._parent_task_for_thread(ch)
        title, ctx = parse_context(text)
        title = (title or text.splitlines()[0])[:120]
        ctx = dict(ctx or {})
        if parent_task:
            task_id = f"{parent_task}-followup-{mid}"
            title = f"↳ 후속: {title}"[:120]
            ctx["parent_task_id"] = parent_task
        else:
            # 스레드는 우리 채널 소속인데 부모 요청을 못 찾았다 — 새 요청으로라도 올린다(유실 방지).
            task_id = f"req-{mid}"
            print(f"warn: thread {ch} 의 부모 요청을 못 찾음 — 새 요청 {task_id} 로 발행", flush=True)
        payload = {
            "task_id": task_id,
            "title": title,
            "goal": text[:4000],
            "source": "discord-thread",
            "channel_id": ch,
            "thread_id": ch,
            "message_id": mid,
            "decision_points": [],
            "context": ctx,
        }
        if parent_task:
            payload["parent_task_id"] = parent_task
        # #10: 발행이 실패하면 seen 에 기록하지 않고 회신도 보내지 않는다 — 성공으로 기록하면
        # 복구 스윕이 워터마크를 전진시켜 이 후속 글을 영영 건너뛴다. False 면 다음 폴에서 재시도.
        if not produce("orchestration.tasks", payload):
            print(f"thread follow-up {mid} (thread {ch}) publish FAILED — not recorded, will retry", flush=True)
            return False
        seen.append(mid)
        self.state["seen_messages"] = seen[-500:]
        save_state(self.state)
        # 스레드 안에 접수 표시(스레드 대화가 이어진다는 신호)
        api("PUT", f"/channels/{ch}/messages/{mid}/reactions/{quote('👀')}/@me")
        api("POST", f"/channels/{ch}/messages", {
            "content": f"접수했습니다. 작업 `{task_id}` 로 버스에 올렸습니다.",
            "message_reference": {"message_id": mid, "fail_if_not_exists": False},
            "allowed_mentions": {"parse": []},
        })
        print(f"thread follow-up {mid} (thread {ch}) -> task {task_id}", flush=True)
        return True

    def on_message(self, d: dict) -> None:
        author = d.get("author") or {}
        if author.get("bot"):
            return
        if str(author.get("id")) != str(USER_ID):
            return
        ch = d.get("channel_id")
        if not ch:
            return
        mid = d.get("id")
        text = (d.get("content") or "").strip()
        # MESSAGE_CONTENT intent 가 제한 모드면 게이트웨이 이벤트 본문이 비어 온다.
        # 그럴 때는 REST 로 그 메시지를 다시 읽어 본문을 채운다.
        if not text:
            code, m = api("GET", f"/channels/{ch}/messages/{mid}")
            if code == 200 and isinstance(m, dict):
                text = (m.get("content") or "").strip()
        # 1) 우리가 만든 결정 스레드 안 글이면 → 그 질문의 자유 문장 답으로 처리
        if self._thread_rid(ch):
            self._handle_thread_reply(ch, mid, text)
            return
        # 2) 부모 채널(q-keyring) 글이면 → 새 작업 요청으로 처리
        if ch == self.state.get("channel_id"):
            self._ingest(ch, mid, text)
            return
        # 3) 그 밖의 **스레드** 글 → 부모 요청의 후속 지시로 처리(버리지 않는다).
        #    (a) 상태의 결과 스레드/요청 원문 추적으로 우리 스레드임이 확정되면 API 없이 바로.
        if self._parent_task_for_thread(ch):
            self._ingest_thread(ch, mid, text)
            return
        #    (b) 아니면 채널 정보로 스레드인지 확인 — 우리 채널 소속이면 후속으로, 남의 것이면 무시.
        parent = self._thread_parent(ch)
        if parent is not None:
            if str(parent) == str(self.state.get("channel_id")):
                self._ingest_thread(ch, mid, text)
            else:
                print(f"thread msg {mid} in foreign thread {ch} (parent {parent}) — ignored", flush=True)
            return
        # 어느 분기에도 안 걸리는 글: 조용히 버리지 말고 로그를 남긴다.
        print(f"unrouted message {mid} channel {ch} — no handler", flush=True)

    def _ingest(self, ch: str, mid: str, text: str) -> bool:
        """메시지 하나를 작업으로 올린다. 이미 본 메시지면 False."""
        text = (text or "").strip()
        if not text:
            return False
        seen = self.state.setdefault("seen_messages", [])
        if mid in seen:
            return False
        title, ctx = parse_context(text)
        title = (title or text.splitlines()[0])[:120]
        task_id = f"req-{mid}"
        payload = {
            "task_id": task_id,
            "title": title,
            "goal": text[:4000],
            "source": "discord",
            "channel_id": ch,
            "message_id": mid,
            "decision_points": [],
        }
        if ctx:
            payload["context"] = ctx
        # #10: 발행 실패면 seen 기록·요청 등록·회신을 하지 않는다(다음 폴 재시도).
        if not produce("orchestration.tasks", payload):
            print(f"request from discord {mid} publish FAILED — not recorded, will retry", flush=True)
            return False
        seen.append(mid)
        self.state["seen_messages"] = seen[-500:]
        # 결과를 원 요청 메시지에 답장하려면 task_id -> (channel, message) 매핑이 필요하다.
        reqs = self.state.setdefault("requests", {})
        reqs[task_id] = {"channel_id": ch, "message_id": mid,
                         "title": title, "created_at": int(time.time())}
        # 매핑은 최근 500개만 유지
        if len(reqs) > 500:
            for k in sorted(reqs, key=lambda x: reqs[x].get("created_at", 0))[:-500]:
                reqs.pop(k, None)
        save_state(self.state)

        # 접수 표시: 리액션 + 한 줄 회신
        api("PUT", f"/channels/{ch}/messages/{mid}/reactions/{quote('👀')}/@me")
        acode, ack = api("POST", f"/channels/{ch}/messages", {
            "content": f"접수했습니다. 작업 `{task_id}` 로 버스에 올렸습니다.",
            "message_reference": {"message_id": mid, "fail_if_not_exists": False},
        })
        if acode in (200, 201) and isinstance(ack, dict) and ack.get("id"):
            reqs[task_id]["ack_msg_id"] = ack["id"]
            save_state(self.state)
        print(f"request from discord {mid} -> task {task_id}", flush=True)
        return True

    def _recent_thread_messages(self, thread_id: str) -> tuple[list[dict], bool]:
        """스레드의 최근 메시지를 복구 지점(watermark)까지 거꾸로 페이징해 모은다(#12).

        결과가 길면 여러 봇 메시지가 사용자 후속 글을 최신 10개 창 밖으로 밀어낸다.
        마지막으로 회수한 지점을 `result_sweep_watermark` 에 저장해 두고, 그 지점에
        닿을 때까지 `before` 로 거꾸로 읽어 빠짐없이 회수한다. 결과는 시간 오름차순
        (오래된 → 최신)으로 **한 번만** 정렬해 돌려준다(#4: 호출부에서 다시 뒤집지 않는다).
        폭주 방지로 최대 50페이지(페이지당 100)까지만 본다.

        반환: (messages_oldest_first, complete).
          complete=True  = 이전 워터마크(또는 스레드 시작)까지 빠짐없이 덮었다 → 워터마크 전진 가능.
          complete=False = HTTP 오류·50페이지 상한으로 중간에 멈춤 → 워터마크를 전진시키면 갭이
                           영구 유실된다. 호출자는 이 경우 워터마크를 보존하고 다음 폴에서 다시 덮는다(#6).

        워터마크는 여기서 전진시키지 않는다 — 수집이 **성공한 뒤** 호출자(sweep_channel)가
        전진시킨다(#3). 재발행 방지는 durable `seen_messages`(state 에 저장)로 하고, 첫 스캔
        (워터마크 없음)에서도 이미 처리한 메시지는 이 durable 목록으로 걸러진다(#2).
        """
        watermarks = self.state.setdefault("result_sweep_watermark", {})
        wm = watermarks.get(thread_id)  # 이 id 보다 오래된 것은 이미 봤다.
        collected: list[dict] = []
        before = None
        pages = 0
        reached = False
        complete = False
        # #2: 이 스레드를 처음 보는 경우(워터마크 없음) 안전한 복구 경계를 세운다.
        # 업그레이드 직후 스레드 전체 히스토리를 거꾸로 훑으면, durable seen_messages(500 상한)에
        # 없는 오래된 사용자 글이 **재발행**될 수 있다. 그래서 첫 스캔은 최신 메시지 1개만 확인해
        # 그 id 를 기준선으로 삼고 히스토리는 ingest 하지 않는다(지금부터 앞으로만 회수).
        # 반환 collected 는 비우고 complete=True 로 두어 호출자가 기준선을 저장하게 한다.
        if not wm:
            tc, first = api("GET", f"/channels/{thread_id}/messages?limit=1")
            if tc == 200 and isinstance(first, list) and first:
                baseline = {"id": first[0].get("id"), "_baseline": True}
                return [baseline], True
            # 첫 페이지를 못 읽으면 경계를 못 세운다 → 갭 보존(다음 폴 재시도).
            return [], False
        while pages < 50:
            q = f"/channels/{thread_id}/messages?limit=100"
            if before:
                q += f"&before={before}"
            tc, tmsgs = api("GET", q)
            if tc != 200 or not isinstance(tmsgs, list):
                break  # #6: HTTP 오류 → 갭 남음, complete=False
            if not tmsgs:
                complete = True  # 메시지가 더 없음 = 덮을 것 없음
                break
            pages += 1
            for m in tmsgs:
                mid = m.get("id")
                # #8: 워터마크를 숫자로 비교한다. 워터마크 메시지가 삭제됐으면 == 비교는 영원히
                # 안 맞아 더 오래된 메시지까지 수집돼 재발행된다. 숫자 id 가 워터마크 이하이면
                # (그 이하는 이미 본 것) 거기서 멈춘다 — 워터마크가 있어도 없어도 그 위만 회수.
                if wm and _id_le(mid, wm):
                    reached = True
                    break
                collected.append(m)
            if reached:
                complete = True  # 이전 워터마크에 닿음 → 이전 갭 다 덮음
                break
            if len(tmsgs) < 100:
                complete = True  # 더 오래된 메시지 없음 → 끝까지 덮음
                break
            before = tmsgs[-1].get("id")  # 이 페이지에서 가장 오래된 것의 before 로 계속
        # while 이 50페이지 상한으로 끝나면 complete 는 False 로 남는다(갭 있음).
        collected.reverse()  # 오래된 것부터 처리하도록(여기서 딱 한 번)
        return collected, complete

    def _sweep_parent_channel(self, ch: str) -> None:
        """부모 채널에서 게이트웨이가 놓친 사용자 요청을 회수한다(복구 스캔).

        일반 요청 결과를 부모 채널로 직접 올리면서, 짧은 결과가 여럿 쌓이면 최신 창이
        결과로 가득 차 게이트웨이가 놓친 요청이 가려진다(PR #28 리뷰 Major). 그래서
        이전 복구 지점(watermark)까지 `before` 로 거꾸로 페이징해 회수하되, 진행 상태를
        durable 하게 저장해 **중단·재개·중복 없이** 모든 메시지를 정확히 한 번씩 본다.

        채널별 durable 상태(state 파일에 저장):
          - parent_sweep_watermark[ch] : 이 id 이하(<=)는 처리 완료(커밋된 하한).
          - parent_sweep_upper[ch]     : 진행 중 스캔의 상한(스캔 시작 시점 최신 id, 고정).
          - parent_sweep_cursor[ch]    : 다음 페이지 `before`(내려갈 커서). 없으면 상한부터.
          - parent_sweep_accepted[ch]  : 이번 스캔에서 발행(수락)한 id — 재읽기 시 중복 발행 방지.
          - parent_sweep_failcount[ch] : id별 발행 실패 횟수 — 영구 실패가 스캔을 막지 않게.

        워터마크는 스캔이 상한부터 하한(또는 채널 끝)까지 끝까지 읽고 발행이 모두 성공한
        뒤에만 상한으로 전진한다. 중간에 페이지 상한/오류/발행 실패로 멈추면 커서·상한·
        accepted 를 보존해 다음 폴에서 **멈춘 지점부터** 이어 간다.
        """
        wm = self.state.setdefault("parent_sweep_watermark", {}).get(ch)
        upper = self.state.setdefault("parent_sweep_upper", {}).get(ch)
        cursor = self.state.setdefault("parent_sweep_cursor", {}).get(ch)
        acc_store = self.state.setdefault("parent_sweep_accepted", {})
        fc_store = self.state.setdefault("parent_sweep_failcount", {})
        acc = set(acc_store.get(ch) or [])
        fc = dict(fc_store.get(ch) or {})

        # 첫 스캔(워터마크 없음): 히스토리를 통째로 훑어 과거 글을 재발행하지 않도록
        # 최신 메시지 1개로 기준선만 세운다. **빈 채널이면 "0" 센티넬**을 저장해, 이후 첫
        # 요청이 들어와도 다음 폴이 그것을 기준선으로 삼아 스킵하지 않게 한다(리뷰 Minor 2).
        if wm is None and upper is None:
            tc, first = api("GET", f"/channels/{ch}/messages?limit=1")
            if tc != 200 or not isinstance(first, list):
                return  # 못 읽음 → 다음 폴 재시도
            if first:
                self.state["parent_sweep_watermark"][ch] = first[0].get("id")
                save_state(self.state)
                print(f"sweep channel {ch}: baseline watermark set to {first[0].get('id')} (no history ingest)", flush=True)
            else:
                self.state["parent_sweep_watermark"][ch] = "0"
                save_state(self.state)
                print(f"sweep channel {ch}: empty channel init marker set to 0 (first request recovered next poll)", flush=True)
            return

        # 스캔 시작: 상한을 지금 최신으로 **고정**한다(스캔 중 새로 오는 글은 다음 스캔 몫).
        if upper is None:
            tc, first = api("GET", f"/channels/{ch}/messages?limit=1")
            if tc != 200 or not isinstance(first, list):
                return
            if not first:
                return  # 채널 비었음 — 할 것 없음
            upper = first[0].get("id")
            self.state["parent_sweep_upper"][ch] = upper
            cursor = None
            acc = set()
            fc = {}
            save_state(self.state)

        pages = 0
        reached_wm = False
        reached_end = False
        page_before = cursor  # 이 페이지를 GET 할 때 쓴 before(재시도 시 여기로 되돌림)
        while pages < PARENT_SWEEP_MAX_PAGES:
            q = f"/channels/{ch}/messages?limit={PARENT_SWEEP_PAGE_LIMIT}"
            if page_before:
                q += f"&before={page_before}"
            tc, msgs = api("GET", q)
            if tc != 200 or not isinstance(msgs, list):
                # 일시 오류: 커서 보존, 다음 폴에서 이어서(리뷰 Major 1 — 재개).
                print(f"sweep channel {ch}: page GET failed {tc} — resume next poll", flush=True)
                break
            if not msgs:
                reached_end = True
                break
            pages += 1
            halted = False
            for m in msgs:  # newest-first
                mid = m.get("id")
                if not mid:
                    continue
                if wm and _id_le(mid, wm):
                    reached_wm = True  # 하한에 닿음 — 이전 갭 다 덮음
                    break
                if _id_le(upper, mid) and mid != upper:
                    continue  # 상한보다 새 메시지 → 다음 스캔에서
                a = m.get("author") or {}
                if a.get("bot") or str(a.get("id")) != str(USER_ID):
                    continue  # 봇 메시지(결과 등)는 요청이 아니다
                text = (m.get("content") or "").strip()
                if not text:
                    continue
                if mid in acc:
                    continue  # 이번 스캔에서 이미 발행
                try:
                    ok = self._ingest(ch, mid, text)
                except Exception:
                    traceback.print_exc()
                    ok = False
                if ok or mid in (self.state.get("seen_messages") or []):
                    acc.add(mid)
                else:
                    # 발행 실패: 이 페이지를 벗어나지 않게 커서를 되돌려 재시도(리뷰 Minor 3).
                    fc[mid] = int(fc.get(mid, 0)) + 1
                    if fc[mid] >= PARENT_SWEEP_MAX_RETRY:
                        # 영구 실패로 보고 넘긴다(스캔이 영영 막히지 않게).
                        print(f"sweep channel {ch}: message {mid} publish failed {fc[mid]}x — give up (skip)", flush=True)
                        acc.add(mid)
                    else:
                        halted = True
                        break
            if reached_wm:
                break
            if halted:
                # 같은 페이지를 다음 폴에서 다시 읽어 실패 건만 재시도(수락 건은 acc 로 스킵).
                self.state["parent_sweep_cursor"][ch] = page_before
                self.state["parent_sweep_accepted"][ch] = list(acc)
                self.state["parent_sweep_failcount"][ch] = fc
                save_state(self.state)
                print(f"sweep channel {ch}: publish failed, halted — resume same page next poll", flush=True)
                return
            if len(msgs) < PARENT_SWEEP_PAGE_LIMIT:
                reached_end = True
                break
            page_before = msgs[-1].get("id")  # 이 페이지 가장 오래된 것의 before 로 계속
            self.state["parent_sweep_cursor"][ch] = page_before
            self.state["parent_sweep_accepted"][ch] = list(acc)
            self.state["parent_sweep_failcount"][ch] = fc
            save_state(self.state)

        if reached_wm or reached_end:
            # 상한부터 하한(또는 채널 끝)까지 끝까지 읽고 발행도 모두 성공 → 상한으로 커밋.
            self.state["parent_sweep_watermark"][ch] = upper
            self.state["parent_sweep_upper"].pop(ch, None)
            self.state["parent_sweep_cursor"].pop(ch, None)
            self.state["parent_sweep_accepted"].pop(ch, None)
            self.state["parent_sweep_failcount"].pop(ch, None)
            save_state(self.state)
            print(f"sweep channel {ch}: scan complete, watermark -> {upper}", flush=True)
        else:
            # 페이지 상한 도달(아직 하한 못 봄): 커서·accepted 보존, 다음 폴 이어서(리뷰 Major 1).
            self.state["parent_sweep_cursor"][ch] = page_before
            self.state["parent_sweep_accepted"][ch] = list(acc)
            self.state["parent_sweep_failcount"][ch] = fc
            save_state(self.state)
            print(f"sweep channel {ch}: page cap reached, cursor={page_before} — resume next poll", flush=True)

    def sweep_channel(self) -> None:
        """게이트웨이가 놓친 메시지를 REST 로 주워온다(백업 입구)."""
        ch = self.state.get("channel_id")
        if not ch:
            return
        # 1) 부모 채널: 사용자 글 → 새 요청 (중단·재개·중복 없는 durable 복구 스캔)
        self._sweep_parent_channel(ch)
        # 2) 우리가 만든 결정 스레드: 미답 스레드의 사용자 자유 문장 답 회수(백업)
        #    Discord 에는 채널 단위 active threads 조회가 없다(`/channels/{id}/threads/active`
        #    는 404). 길드 단위 엔드포인트를 부모 채널로 걸러 쓴다(2026-12-19: 이 404 때문에
        #    백업 경로가 늘 비어 있어 스레드의 자유 문장 답이 회수되지 않았다).
        guild = GUILD or self.state.get("guild_id")
        code, data = (api("GET", f"/guilds/{guild}/threads/active") if guild else (0, None))
        if code == 200 and isinstance(data, dict):
            for t in data.get("threads", []):
                if str(t.get("parent_id") or "") != str(ch):
                    continue  # 다른 시스템/채널의 스레드
                tid = t.get("id")
                rid = self._thread_rid(tid) if tid else None
                if not rid:
                    continue
                meta = self.state["questions"].get(rid)
                if not meta or meta.get("answered"):
                    continue
                tc, tmsgs = api("GET", f"/channels/{tid}/messages?limit=10")
                if tc != 200 or not isinstance(tmsgs, list):
                    continue
                for m in reversed(tmsgs):
                    a = m.get("author") or {}
                    if a.get("bot") or str(a.get("id")) != str(USER_ID):
                        continue
                    text = (m.get("content") or "").strip()
                    if not text:
                        continue
                    self._handle_thread_reply(tid, m.get("id"), text)
                    break
        # 3) 결과/작업 스레드: 게이트웨이가 놓친 사용자 후속 글 회수(백업)
        #    결과가 여러 메시지로 길게 올라가면 사용자 후속 글이 최신 10개 창 밖으로
        #    밀려날 수 있다(#12). 저장된 복구 지점(watermark)까지 거꾸로 페이징해 회수한다.
        #    - _recent_thread_messages 가 오래된→최신 순으로 한 번만 정렬해 돌려준다(#4).
        #    - 워터마크는 **수집이 성공(complete)하고 그 안의 글이 모두 정상 ingest 된 뒤에만**
        #      전진시킨다(#3·#6). 중간 실패·페이지 상한이면 워터마크를 보존해 다음 폴에서 다시 덮는다.
        watermarks = self.state.setdefault("result_sweep_watermark", {})
        for th in list((self.state.get("result_threads") or {}).values()) + \
                list((self.state.get("orphan_threads") or {}).values()):
            tmsgs, complete = self._recent_thread_messages(th)
            if not tmsgs:
                # 수집된 게 없어도, 끝까지 덮었으면(빈 스레드 등) 워터마크는 손대지 않는다.
                continue
            # #2: 첫 스캔 기준선 — 히스토리는 ingest 하지 않고 최신 id 만 워터마크로 세운다.
            if len(tmsgs) == 1 and tmsgs[0].get("_baseline"):
                if complete and tmsgs[0].get("id"):
                    watermarks[th] = tmsgs[0]["id"]
                    print(f"sweep thread {th}: baseline watermark set to {tmsgs[0]['id']} (no history ingest)", flush=True)
                continue
            all_ok = True
            # 2차리뷰 Minor2: 불완전 스윕에서 ingest 한 메시지 id 를 스레드별로 durable 하게 남긴다.
            # seen_messages 는 전역 500개 롤링 캐시라, 갭이 500개를 넘으면 오래된 id 가 밀려나
            # 다음 스윕에서 같은 글이 재발행된다. 스윕 완료(워터마크 전진) 전까지 이 목록으로 중복을 막는다.
            sweep_seen = self.state.setdefault("result_sweep_seen", {})
            seen_here = set(sweep_seen.get(th) or [])
            for m in tmsgs:
                a = m.get("author") or {}
                if a.get("bot") or str(a.get("id")) != str(USER_ID):
                    continue
                mid = m.get("id")
                text = (m.get("content") or "").strip()
                if not mid or not text:
                    continue
                if mid in (self.state.get("seen_messages") or []) or mid in seen_here:
                    # #9: 전역 seen 캐시에 있어 건너뛰는 id 도 이 스레드의 seen_here 에 남긴다.
                    # 갭이 500개를 넘어 전역 캐시에서 밀려나도, 스윕 완료(워터마크 전진) 전까지는
                    # seen_here 로 재발행을 막는다. 워터마크가 갭을 덮을 때 함께 비운다.
                    seen_here.add(mid)
                    continue
                # _ingest_thread 는 성공 시 True, 이미 본 메시지/빈 글이면 False, **발행 실패도 False**.
                # 여기 도달했다는 건 mid 가 seen_messages·seen_here 에 없다는 뜻이라, False 는
                # 곧 발행 실패다. 실패면 seen_here 에 넣지 않고 all_ok=False 로 워터마크 전진을 막아
                # 다음 폴에서 재시도하게 한다(#10).
                try:
                    if self._ingest_thread(th, mid, text):
                        seen_here.add(mid)
                    else:
                        all_ok = False
                except Exception:
                    traceback.print_exc()
                    all_ok = False
            # 이전 복구 갭을 끝까지 덮었고(complete) 발행 경로에서 예외가 없었을 때만 전진.
            # collected[0] 이 이번에 본 가장 최신 메시지(오름차순의 마지막).
            if complete and all_ok:
                watermarks[th] = tmsgs[-1].get("id")
                sweep_seen.pop(th, None)  # 워터마크가 갭을 덮었으니 durable 스킵 목록은 비운다
            else:
                # 불완전: 이번에 ingest 한 id 를 durable 하게 보존해 다음 스윕의 재발행을 막는다.
                sweep_seen[th] = list(seen_here)[-5000:]
                print(f"sweep thread {th}: incomplete scan (complete={complete}, ok={all_ok}) — watermark preserved", flush=True)
        save_state(self.state)  # 워터마크(result_sweep_watermark) 저장

    # --- main loop
    async def run(self) -> None:
        backoff = 3
        while True:
            reason = "connect"          # 이번 연결이 끝난 이유(로그·계측용)
            last_op = None              # 마지막으로 받은 게이트웨이 op
            connected_at = time.time()
            try:
                async with connect("wss://gateway.discord.gg/?v=10&encoding=json",
                                   proxy=PROXY, max_size=2 ** 24, open_timeout=30,
                                   ping_interval=None) as ws:
                    hello = json.loads(await asyncio.wait_for(ws.recv(), 30))
                    interval = hello["d"]["heartbeat_interval"] / 1000.0
                    print(f"gateway hello, heartbeat {interval:.1f}s", flush=True)

                    hb = asyncio.create_task(self.heartbeat(ws, interval))
                    try:
                        await ws.send(json.dumps({
                            "op": 2, "d": {
                                "token": TOKEN, "intents": (1 << 9) | (1 << 15),
                                "properties": {"os": "linux", "browser": "keyring", "device": "keyring"},
                            },
                        }))
                        async for raw in ws:
                            msg = json.loads(raw)
                            op = msg.get("op")
                            last_op = op
                            if op == 0:
                                self.seq = msg.get("s")
                                t = msg.get("t")
                                if t == "READY":
                                    self.session_id = (msg.get("d") or {}).get("session_id")
                                    self.bot_id = ((msg.get("d") or {}).get("user") or {}).get("id")
                                    print(f"READY bot {self.bot_id} session {self.session_id}", flush=True)
                                    self._record_ready()
                                    backoff = 3
                                elif t == "INTERACTION_CREATE":
                                    try:
                                        await self.on_interaction(msg.get("d") or {})
                                    except Exception:
                                        traceback.print_exc()
                                elif t == "MESSAGE_CREATE":
                                    try:
                                        self.on_message(msg.get("d") or {})
                                    except Exception:
                                        traceback.print_exc()
                            elif op == 11:
                                pass
                            elif op == 7:
                                reason = "reconnect_op7"
                                print("gateway requested reconnect", flush=True)
                                break
                            elif op == 9:
                                reason = "invalid_session_op9"
                                print("gateway invalid session", flush=True)
                                self.session_id = None
                                await asyncio.sleep(3)
                                break
                        else:
                            # async for 가 예외 없이 끝남 = 서버가 소켓을 정상 종료
                            reason = "closed_clean"
                    finally:
                        hb.cancel()
            except Exception as e:
                reason = f"exception:{type(e).__name__}"
                print(f"gateway error: {type(e).__name__}: {e!r} "
                      f"(reason={reason} last_op={last_op} seq={self.seq} "
                      f"uptime={time.time() - connected_at:.0f}s)", flush=True)
            else:
                if reason in ("reconnect_op7", "invalid_session_op9", "closed_clean"):
                    print(f"gateway loop ended: {reason} last_op={last_op} seq={self.seq} "
                          f"uptime={time.time() - connected_at:.0f}s", flush=True)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def _record_ready(self) -> None:
        """시간당 READY(재연결) 횟수를 파일에 남겨 패턴을 본다."""
        try:
            now = datetime.now(KST)
            bucket = now.strftime("%Y-%m-%d %H")
            path = os.path.join(ROOT, "state", "gateway_ready_counts.json")
            try:
                with open(path) as f:
                    counts = json.load(f)
            except Exception:
                counts = {}
            counts[bucket] = int(counts.get(bucket, 0)) + 1
            # 최근 48버킷만 유지
            for k in sorted(counts)[:-48]:
                counts.pop(k, None)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(counts, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            pass

    async def heartbeat(self, ws, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
        except asyncio.CancelledError:
            return
        except Exception as e:
            # 하트비트 전송 실패 = 소켓이 죽은 것. 조용히 return 하면 run() 은 그대로 살아
            # 좀비 연결로 남는다. 로그를 남기고 소켓을 닫아 run() 의 재연결을 유도한다.
            print(f"heartbeat failed: {type(e).__name__}: {e!r} "
                  f"(seq={self.seq}) → forcing reconnect", flush=True)
            try:
                await ws.close()
            except Exception:
                pass
            return

    async def poll_requests(self) -> None:
        while True:
            try:
                await asyncio.to_thread(post_pending_sync, self.state)
            except Exception:
                traceback.print_exc()
            try:
                await asyncio.to_thread(_retry_pending_buttons, self.state)
            except Exception:
                traceback.print_exc()
            try:
                await asyncio.to_thread(_retry_pending_results, self.state)
            except Exception:
                traceback.print_exc()
            try:
                await asyncio.to_thread(_reply_result_sync, self.state)
            except Exception:
                traceback.print_exc()
            try:
                await asyncio.to_thread(self.sweep_channel)
            except Exception:
                traceback.print_exc()
            try:
                await asyncio.to_thread(cleanup_threads, self.state)
            except Exception:
                traceback.print_exc()
            # 마감 지난 미답 질문 재알림 + 기본값 적용(수명주기).
            try:
                await asyncio.to_thread(process_decision_lifecycle, self.state)
            except Exception:
                traceback.print_exc()
            try:
                await asyncio.to_thread(sweep_parent_channel, self.state, self.bot_id)
            except Exception:
                traceback.print_exc()
            # 무한 증가 방지: 질문 기록(200)·결과 메시지 추적(24h/500)을 주기적으로 정리
            try:
                await asyncio.to_thread(_prune_state, self.state)
            except Exception:
                traceback.print_exc()
            await asyncio.sleep(10)


def _prune_state(state: dict) -> None:
    """질문 기록·결과 메시지 추적을 정리하고, 실제로 바뀌었으면 상태를 저장한다."""
    before_q = len(state.get("questions") or {})
    before_r = len(state.get("result_msgs") or {})
    prune_questions(state)
    prune_result_msgs(state)
    after_q = len(state.get("questions") or {})
    after_r = len(state.get("result_msgs") or {})
    if after_q != before_q or after_r != before_r:
        save_state(state)
        print(f"prune: questions {before_q}->{after_q}, result_msgs {before_r}->{after_r}", flush=True)


def _replay_undelivered(state: dict) -> None:
    """기동 시: DB(results)에 착지했지만 delivered_at 이 NULL 인 결과를 다시 전달한다.

    토픽이 24h 만료돼 `rpk` 로 다시 긁을 수 없어도, DB 원장에 남은 미전달 결과를
    복구한다(승관님 2026-12-12 "재생도 DB 로"). 이미 토픽에서 재소비될 결과는 오프셋이
    전진 안 돼 다음 폴에서 정상 처리되므로 중복되지 않는다 — 이 함수는 **오프셋이 이미
    지나버린**(토픽 만료 등) 미전달 행만 다시 밀어 넣는다.
    """
    if RESULT_LEDGER is None:
        return
    import state_db
    try:
        rows = state_db.undelivered_results(RESULT_LEDGER)
    except Exception:
        traceback.print_exc()
        return
    offs = state.get("result_offsets") or {}
    for r in rows:
        part = str(r.get("partition"))
        off = int(r.get("offset", 0))
        # 오프셋이 아직 이 지점 전이면 다음 consume 이 자연히 다시 준다 — 건너뛴다.
        try:
            if int(offs.get(part, 0)) <= off:
                continue
        except (TypeError, ValueError):
            continue
        payload = {"task_id": r.get("task_id"), "status": r.get("status"),
                   "summary": r.get("summary")}
        if r.get("detail"):
            payload["detail"] = r.get("detail")
        try:
            _deliver_one_result(state, part, off, payload)
        except Exception:
            traceback.print_exc()


def _deliver_one_result(state: dict, part: str, offset: int, res: dict) -> None:
    """단일 결과를 전달 경로로 흘려보낸다(재생용). _reply_result_sync 의 레코드 루프 1회분과
    같은 일을 하되, consume 없이 한 레코드만 처리한다.

    간단·안전을 위해 consume_new 를 잠시 이 레코드 하나만 내도록 패치해 재사용한다.
    """
    _orig = consume_new

    def _one(topic, offsets):
        return [{"partition": part, "offset": offset, "parsed": res}]
    globals()["consume_new"] = _one
    try:
        # 오프셋을 이 레코드 '직전'으로 맞춰 두어야 _reply_result_sync 가 이 레코드를 처리한다.
        offs = state.setdefault("result_offsets", {})
        saved = offs.get(part)
        offs[part] = offset
        _reply_result_sync(state)
        # 처리 후 오프셋은 _reply_result_sync 가 전진시킨다(전달 성공 시).
    finally:
        globals()["consume_new"] = _orig
        if saved is not None:
            # 원래 오프셋보다 뒤로 가지 않게 보정(전달 실패 시엔 원래대로).
            cur = state.get("result_offsets", {}).get(part)
            if cur is None or int(cur) < int(saved):
                state["result_offsets"][part] = saved


async def main() -> None:
    if not TOKEN or not GUILD:
        print("DISCORD_BOT_TOKEN / DISCORD_GUILD_ID missing", file=sys.stderr)
        sys.exit(2)
    if not USER_ID:
        print("DISCORD_ASK_USER_ID is required: set it to the Discord user id "
              "whose messages are treated as requests.", file=sys.stderr)
        sys.exit(2)
    _init_result_ledger()  # 결과 착지 원장(results)·소비자 오프셋을 DB 로 켠다
    code, me = api("GET", "/users/@me")
    print(f"logged in: {code} {(me or {}).get('username')}", flush=True)
    b = Bridge()
    asyncio.create_task(_log_rotation())
    try:
        await asyncio.to_thread(_replay_undelivered, b.state)
    except Exception:
        traceback.print_exc()
    await asyncio.gather(b.run(), b.poll_requests())


async def _log_rotation() -> None:
    while True:
        rotate_log()
        await asyncio.sleep(600)


if __name__ == "__main__":
    asyncio.run(main())
