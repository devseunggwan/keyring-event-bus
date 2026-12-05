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
import subprocess
import sys
import time
import traceback
import threading
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import websockets
from websockets.asyncio.client import connect

ROOT = os.path.expanduser("~/workspace/orchestrator")
STATE_PATH = os.path.join(ROOT, "state", "discord_bridge.json")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
REQ_TOPIC = "orchestration.decision_requests"
ANS_TOPIC = "orchestration.decisions"
API = "https://discord.com/api/v10"
TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
GUILD = os.environ.get("DISCORD_GUILD_ID", "")
USER_ID = os.environ.get("DISCORD_ASK_USER_ID", "")
CHANNEL_NAME = os.environ.get("DISCORD_DECISION_CHANNEL", "q-keyring")
PROXY = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None
KST = timezone(timedelta(hours=9))
DELETE_AFTER_SECS = 90
THREAD_CLEANUP_SECS = 300   # 답 반영 후 스레드 정리까지 유예 (5분)
CHANNEL_SWEEP_INTERVAL = 1800   # q-keyring 채널 주기 청소 간격 (30분)
CHANNEL_KEEP_SECS = 86400       # 봇 메시지 보존 기간 (24시간)
SWEEP_MAX_DELETE = 50           # 한 번 청소에서 지울 최대 개수 (레이트리밋 방지)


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


# ---------------------------------------------------------------- state

def load_state() -> dict:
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
    return s


STATE_LOCK = threading.RLock()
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
    with STATE_LOCK:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- kafka

def produce(topic: str, payload: dict) -> None:
    subprocess.run(["rpk", "topic", "produce", topic, "-f", "%v"],
                   input=json.dumps(payload, ensure_ascii=False).encode(),
                   env=dict(os.environ, RPK_BROKERS=BROKERS), check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def consume(topic: str) -> list[dict]:
    """consume_all.sh 로 high_watermark 만큼만 읽어 즉시 끝낸다."""
    helper = os.path.join(ROOT, "bin", "consume_all.sh")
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
            rec["parsed"] = json.loads(val) if isinstance(val, str) else val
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
    out = []
    for o in opts:
        if isinstance(o, dict):
            label = o.get("label") or ""
            note = o.get("note")
            out.append(f"{label}" + (f": {note}" if note else ""))
        else:
            out.append(str(o))
    return out


def build_message(req: dict, num: int) -> tuple[str, list, str]:
    title = (req.get("title") or "결정 질문").strip()
    body = (req.get("body") or "").strip()
    opts = req.get("options") or []
    rec = req.get("recommended")
    labels = option_labels(opts)

    lines = [f"<@{USER_ID}> 질문 #{num}", f"**{title}**", ""]
    if body:
        lines += [body, ""]
    if labels:
        lines.append("**선택지**")
        for i, label in enumerate(labels[:20], 1):
            lines.append(f"{i}. {label}")
        lines.append("")
    if rec:
        lines.append(f"추천: {rec}")
    link = req.get("link")
    if link:
        lines.append(f"참고 링크: {link}")
    sess = req.get("session") or req.get("task_id") or "키링 오케스트레이터"
    lines.append(f"묻는 세션: {sess}")
    lines += ["", "아래 버튼으로 고르거나 **직접 입력**을 눌러 답해 주세요."]
    content = "\n".join(lines)[:1900]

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
    head = f"✅ **{meta.get('title')}** (질문 #{meta.get('num')})"
    return f"{head}\n답: **{decision[:1500]}**\n전달했습니다. 이 메시지는 곧 사라집니다."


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
            "answered": False, "cleaned": False,
            "created_at": int(time.time()),
        }
        offs[part] = nxt
        save_state(state)
        print(f"posted {rid} -> #{num} thread {thread_id} msg {msg['id']}", flush=True)


async def delete_later(channel_id: str, message_id: str, secs: int) -> None:
    await asyncio.sleep(secs)
    code, _ = api("DELETE", f"/channels/{channel_id}/messages/{message_id}")
    print(f"deleted {message_id} -> {code}", flush=True)


def _reply_result_sync(state: dict) -> None:
    """orchestration.results 를 오프셋 포인터로 따라가며, 요청(req-*) 결과를 원 메시지에 답장한다."""
    offs = state.setdefault("result_offsets", {})
    reqs = state.setdefault("requests", {})
    replied = state.setdefault("replied_results", [])
    for rec in consume_new("orchestration.results", offs):
        part = str(rec.get("partition"))
        nxt = int(rec.get("offset", 0)) + 1
        res = rec.get("parsed") or {}
        tid = res.get("task_id") or ""
        key = f"{part}:{rec.get('offset')}"
        # 우리가 만든 요청(task_id req-*)에만 답장한다.
        if not tid.startswith("req-") or tid not in reqs or key in replied:
            offs[part] = nxt
            save_state(state)
            continue
        meta = reqs[tid]
        summary = (res.get("summary") or res.get("status") or "").strip()
        status = res.get("status") or ""
        icon = "✅" if status == "done" else ("⚠️" if status else "")
        content = f"{icon} **요청 처리 결과** ({tid})\n{summary[:1700]}\n\n확인하셨으면 아래 **확인** 버튼을 눌러 이 메시지를 정리하세요.".strip()
        # 결과 메시지 id 를 버튼 custom_id 에 실어 두면, 눌렀을 때 그 메시지를 지울 수 있다.
        rid = f"res:{tid}:{part}:{rec.get('offset')}"
        components = [{"type": 1, "components": [
            {"type": 2, "style": 3, "label": "확인", "custom_id": rid[:100]},
        ]}]
        code, msg = api("POST", f"/channels/{meta['channel_id']}/messages", {
            "content": content[:1900],
            "components": components,
            "message_reference": {"message_id": meta["message_id"], "fail_if_not_exists": False},
            "allowed_mentions": {"parse": []},
        })
        print(f"replied result {tid} -> {code}", flush=True)
        if code in (200, 201):
            replied.append(key)
            state["replied_results"] = replied[-500:]
            if isinstance(msg, dict) and msg.get("id"):
                state.setdefault("result_msgs", {})[rid] = {
                    "channel_id": meta["channel_id"], "message_id": msg["id"]}
        offs[part] = nxt
        save_state(state)



MAX_QUESTIONS = 200


def prune_questions(state: dict) -> None:
    """답이 끝나고 정리된 질문 기록은 최근 것만 남긴다(무한 증가 방지)."""
    qs = state.get("questions") or {}
    if len(qs) <= MAX_QUESTIONS:
        return
    done = sorted(
        ((k, v) for k, v in qs.items()
         if v.get("answered") and v.get("cleaned") and not v.get("cleanup_due")),
        key=lambda kv: kv[1].get("created_at") or 0,
    )
    drop = len(qs) - MAX_QUESTIONS
    for k, _ in done[:max(0, drop)]:
        qs.pop(k, None)


def mark_answered(rid: str, decision: str, note: str, state: dict) -> None:
    meta = state["questions"].get(rid)
    if not meta or meta.get("answered"):
        return
    meta["answered"] = True
    meta["decision"] = decision
    meta["cleanup_due"] = int(time.time()) + THREAD_CLEANUP_SECS
    save_state(state)
    produce(ANS_TOPIC, {
        "task_id": meta.get("task_id"),
        "decision": decision,
        "note": note[:200],
        "question_no": meta.get("num"),
        "message_id": meta.get("message_id"),
        "source": "discord",
    })
    api("PATCH", f"/channels/{meta['channel_id']}/messages/{meta['message_id']}",
        {"content": answered_content(meta, decision), "components": []})
    # 스레드는 아직 지우지 않고 5분 유예 동안 보관(archive). 폴링이 cleanup_due 지나면 삭제한다.
    tid = meta.get("thread_id")
    if tid:
        api("PATCH", f"/channels/{tid}", {"archived": True})
    print(f"answered {rid}: {decision} (cleanup in {THREAD_CLEANUP_SECS}s)", flush=True)


def cleanup_threads(state: dict) -> None:
    """cleanup_due 가 지난 스레드를 정리한다. 상태 파일 기반이라 재시작에도 이어진다."""
    now = int(time.time())
    qs = state.get("questions") or {}
    changed = False
    for rid, meta in list(qs.items()):
        if not meta.get("answered") or meta.get("cleaned"):
            continue
        due = meta.get("cleanup_due")
        if due is None or int(due) > now:
            continue
        tid = meta.get("thread_id")
        if tid:
            code, _ = api("DELETE", f"/channels/{tid}")
            print(f"cleanup thread {tid} ({rid}) -> {code}", flush=True)
            if code in (200, 204):
                meta["cleaned"] = True
                meta.pop("cleanup_due", None)
                changed = True
        else:
            # 스레드가 없던 옛 질문: 폼 메시지라도 지운다
            code, _ = api("DELETE", f"/channels/{meta['channel_id']}/messages/{meta['message_id']}")
            if code in (200, 204):
                meta["cleaned"] = True
                meta.pop("cleanup_due", None)
                changed = True
    if changed:
        save_state(state)


def sweep_parent_channel(state: dict, bot_id: str | None) -> None:
    """q-keyring 부모 채널의 봇 잡글(접수 안내·결과 답장 등)을 주기적으로 청소한다.
    - 승관님 글, 미답 결정, 진행 중 요청(결과 대기)은 절대 건드리지 않는다.
    - CHANNEL_KEEP_SECS(24h) 지난 봇 메시지만, 한 번에 최대 SWEEP_MAX_DELETE 개.
    - last_channel_sweep 를 상태 파일에 저장 → 재시작에도 이어진다.
    """
    ch = state.get("channel_id")
    if not ch or not bot_id:
        return
    now = int(time.time())
    last = int(state.get("last_channel_sweep") or 0)
    if now - last < CHANNEL_SWEEP_INTERVAL:
        return
    # 진행 중 요청의 원 요청 메시지는 보존 (대개 승관님 글이라 어차피 안 지워지지만 명시)
    # 결과 답장은 24h 규칙을 따른다(확인 버튼 누르면 즉시 삭제, 안 누르면 24h 뒤).
    keep_msgs: set[str] = set()
    for meta in (state.get("requests") or {}).values():
        if meta.get("message_id"):
            keep_msgs.add(str(meta["message_id"]))
    # 미답 결정 스레드는 스레드라 채널 일반 메시지 목록엔 안 나오지만, 혹시 몰라 보존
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
            continue  # 진행 중 요청 관련 보존
        # Discord snowflake → 생성 시각(ms)으로 나이 계산
        try:
            created_ms = (int(mid) >> 22) + 1420070400000
        except Exception:
            continue
        if now - created_ms / 1000 < CHANNEL_KEEP_SECS:
            continue  # 최근 24h 보존
        dcode, _ = api("DELETE", f"/channels/{ch}/messages/{mid}")
        if dcode in (200, 204):
            deleted += 1
        time.sleep(0.3)  # 레이트리밋 완화
    state["last_channel_sweep"] = now
    save_state(state)
    print(f"channel sweep: deleted {deleted} old bot msgs", flush=True)


def resolve_index(meta: dict, idx: int) -> str:
    labels = option_labels(meta.get("options") or [])
    if 0 <= idx < len(labels):
        return labels[idx]
    return f"선택지 {idx + 1}"


# ---------------------------------------------------------------- gateway

class Bridge:
    def __init__(self) -> None:
        self.state = load_state()
        self.seq: int | None = None
        self.session_id: str | None = None
        self.bot_id: str | None = None

    # --- interaction handling
    async def on_interaction(self, d: dict) -> None:
        itype = d.get("type")
        iid, token = d.get("id"), d.get("token")
        data = d.get("data") or {}
        cid = data.get("custom_id") or ""

        if itype == 3:  # MESSAGE_COMPONENT
            # 결과 확인 버튼: 누르면 그 결과 메시지를 지운다.
            if cid.startswith("res:"):
                rm = self.state.get("result_msgs", {}).get(cid)
                api_interaction(iid, token, {"type": 6})  # ACK
                if rm:
                    code, _ = api("DELETE", f"/channels/{rm['channel_id']}/messages/{rm['message_id']}")
                    print(f"result ack delete {rm['message_id']} -> {code}", flush=True)
                    self.state.get("result_msgs", {}).pop(cid, None)
                    save_state(self.state)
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
                mark_answered(rid, decision, decision, self.state)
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
    def on_message(self, d: dict) -> None:
        author = d.get("author") or {}
        if author.get("bot"):
            return
        if str(author.get("id")) != str(USER_ID):
            return
        ch = d.get("channel_id")
        if not ch or ch != self.state.get("channel_id"):
            return
        mid = d.get("id")
        text = (d.get("content") or "").strip()
        # MESSAGE_CONTENT intent 가 제한 모드면 게이트웨이 이벤트 본문이 비어 온다.
        # 그럴 때는 REST 로 그 메시지를 다시 읽어 본문을 채운다.
        if not text:
            code, m = api("GET", f"/channels/{ch}/messages/{mid}")
            if code == 200 and isinstance(m, dict):
                text = (m.get("content") or "").strip()
        self._ingest(ch, mid, text)

    def _ingest(self, ch: str, mid: str, text: str) -> bool:
        """메시지 하나를 작업으로 올린다. 이미 본 메시지면 False."""
        text = (text or "").strip()
        if not text:
            return False
        seen = self.state.setdefault("seen_messages", [])
        if mid in seen:
            return False
        title = text.splitlines()[0][:120]
        task_id = f"req-{mid}"
        produce("orchestration.tasks", {
            "task_id": task_id,
            "title": title,
            "goal": text[:4000],
            "source": "discord",
            "channel_id": ch,
            "message_id": mid,
            "decision_points": [],
        })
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

    def sweep_channel(self) -> None:
        """게이트웨이가 놓친 메시지를 REST 로 주워온다(백업 입구)."""
        ch = self.state.get("channel_id")
        if not ch:
            return
        code, msgs = api("GET", f"/channels/{ch}/messages?limit=20")
        if code != 200 or not isinstance(msgs, list):
            return
        # 오래된 것부터 처리
        for m in reversed(msgs):
            a = m.get("author") or {}
            if a.get("bot") or str(a.get("id")) != str(USER_ID):
                continue
            mid = m.get("id")
            if not mid:
                continue
            text = (m.get("content") or "").strip()
            if not text:
                # 제한 모드에서도 REST 응답에는 본문이 실려 온다. 비었으면 건너뛴다.
                continue
            self._ingest(ch, mid, text)

    # --- main loop
    async def run(self) -> None:
        backoff = 3
        while True:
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
                            if op == 0:
                                self.seq = msg.get("s")
                                t = msg.get("t")
                                if t == "READY":
                                    self.session_id = (msg.get("d") or {}).get("session_id")
                                    self.bot_id = ((msg.get("d") or {}).get("user") or {}).get("id")
                                    print(f"READY bot {self.bot_id} session {self.session_id}", flush=True)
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
                                print("gateway requested reconnect", flush=True)
                                break
                            elif op == 9:
                                print("gateway invalid session", flush=True)
                                self.session_id = None
                                await asyncio.sleep(3)
                                break
                    finally:
                        hb.cancel()
            except Exception as e:
                print(f"gateway error: {type(e).__name__}: {e}", flush=True)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def heartbeat(self, ws, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def poll_requests(self) -> None:
        while True:
            try:
                await asyncio.to_thread(post_pending_sync, self.state)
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
            try:
                await asyncio.to_thread(sweep_parent_channel, self.state, self.bot_id)
            except Exception:
                traceback.print_exc()
            await asyncio.sleep(10)


async def main() -> None:
    if not TOKEN or not GUILD:
        print("DISCORD_BOT_TOKEN / DISCORD_GUILD_ID missing", file=sys.stderr)
        sys.exit(2)
    code, me = api("GET", "/users/@me")
    print(f"logged in: {code} {(me or {}).get('username')}", flush=True)
    b = Bridge()
    asyncio.create_task(_log_rotation())
    await asyncio.gather(b.run(), b.poll_requests())


async def _log_rotation() -> None:
    while True:
        rotate_log()
        await asyncio.sleep(600)


if __name__ == "__main__":
    asyncio.run(main())
