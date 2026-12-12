#!/usr/bin/env python3
"""post_daily.py — 크론 결과를 **날짜별 디스코드 스레드**에 전송한다.

승관님 요청(2026-12-12 00:46): "크론으로 찍은 걸 일자마다 디스코드 스레드로 전송하면 좋겠습니다"

동작:
  1) 채널(q-keyring)에서 그 날짜 스레드(예: "📅 2026-12-12")를 찾는다.
  2) 없으면 만든다(스레드 id 를 state/daily_threads.json 에 날짜별로 기억).
  3) 본문을 그 스레드에 게시한다. 2000자 넘으면 잘라 여러 개로.

사용:
  post_daily.py --text "본문"                # 또는 stdin 으로 본문
  post_daily.py --file /path/to/report.md    # 파일 내용을 올린다
  옵션: --channel <id> (기본 q-keyring) --date YYYY-MM-DD (기본 오늘, Asia/Seoul)
        --title "제목"  (본문 앞에 굵게 붙는다)
  --dry  실제 게시 없이 어느 스레드로 갈지만 출력.

종료코드: 0 성공, 1 실패(이유 stderr).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import tempfile
import os
import subprocess
import sys

API = "https://discord.com/api/v10"
DEFAULT_CHANNEL = "1578736058927939725"  # q-keyring
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATE = os.path.join(ROOT, "state", "daily_threads.json")
LIMIT = 1900


def token() -> str:
    for p in (os.path.expanduser("~/.config/keyring/discord_bot.env"),
              os.path.join(ROOT, ".env")):
        if not os.path.exists(p):
            continue
        for line in open(p):
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            if "=" not in line or line.startswith("#"):
                continue
            k, v = line.split("=", 1)
            if k.strip() in ("DISCORD_BOT_TOKEN", "DISCORD_TOKEN"):
                return v.strip().strip('"').strip("'")
    return os.environ.get("DISCORD_BOT_TOKEN") or os.environ.get("DISCORD_TOKEN") or ""


def api(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    tok = token()
    if not tok:
        return 0, {"message": "no discord token"}
    cmd = ["curl", "-sS", "-m", "20", "-X", method, f"{API}{path}",
           "-H", f"Authorization: Bot {tok}",
           "-H", "Content-Type: application/json",
           "-w", "\n%{http_code}"]
    if body is not None:
        cmd += ["-d", json.dumps(body, ensure_ascii=False)]
    p = subprocess.run(cmd, capture_output=True)
    out = (p.stdout or b"").decode() or ""
    payload, _, code = out.rpartition("\n") if "\n" in out else (out, "", "0")
    try:
        data = json.loads(payload) if payload.strip() else None
    except Exception:
        data = None
    return int(code or 0), data


def load_state() -> dict:
    try:
        with open(STATE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_state(d: dict) -> None:
    """고유 임시 파일 + os.replace. 두 프로세스가 동시에 저장해도 서로의 경로를 지우지 않는다."""
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE), prefix=".daily_threads_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def thread_name(date: str) -> str:
    return f"📅 {date}"


def _cache_key(ch: str, date: str) -> str:
    """캐시 키는 채널+날짜. 날짜만으로 키를 잡으면 다른 채널의 스레드를 재사용해 엉뚱한 곳에 보낸다."""
    return f"{ch}:{date}"


def _thread_ok(tid: str, ch: str) -> dict | None:
    """스레드가 살아 있고 이 채널 소속인지 확인한다. 아니면 None."""
    code, d = api("GET", f"/channels/{tid}")
    if code != 200 or not isinstance(d, dict):
        return None
    if str(d.get("parent_id") or "") != str(ch):
        return None
    return d


def _guild_id() -> str:
    return os.environ.get("DISCORD_GUILD_ID") or os.environ.get("KEYRING_GUILD_ID") or "1524275350581018694"


def _find_in_channel(ch: str, name: str) -> str | None:
    """이름으로 스레드를 찾는다. 길드 활성 스레드 → 채널 아카이브 공개 스레드 순.

    Discord 에는 채널 단위 활성 스레드 목록 라우트가 없다(`/channels/{id}/threads/active` 는 404).
    활성은 길드 단위(`/guilds/{gid}/threads/active`)로 받아 parent_id 로 거른다.
    """
    code, d = api("GET", f"/guilds/{_guild_id()}/threads/active")
    if code == 200 and isinstance(d, dict):
        for t in d.get("threads", []) or []:
            if t.get("name") == name and str(t.get("parent_id") or "") == str(ch):
                return t["id"]
    # 아카이브된 공개 스레드도 본다(오래된 날짜를 다시 보낼 때 중복 생성을 막는다).
    before = None
    for _ in range(10):
        q = "?limit=100&before=" + before if before else "?limit=100"
        code, d = api("GET", f"/channels/{ch}/threads/archived/public{q}")
        if code != 200 or not isinstance(d, dict):
            break
        for t in d.get("threads", []) or []:
            if t.get("name") == name:
                return t["id"]
        if not d.get("has_more"):
            break
        threads = d.get("threads") or []
        if not threads:
            break
        before = threads[-1].get("thread_metadata", {}).get("archive_timestamp")
        if not before:
            break
    return None


def find_or_create_thread(ch: str, date: str, dry: bool) -> tuple[str, str]:
    """(thread_id, how) — how 는 'cached'|'found'|'created'|'dry'."""
    st = load_state()
    by_date = st.setdefault("by_date", {})
    key = _cache_key(ch, date)
    name = thread_name(date)

    cached = by_date.get(key)
    if cached:
        d = _thread_ok(cached, ch)
        if d is not None:
            if d.get("thread_metadata", {}).get("archived") and not dry:
                api("PATCH", f"/channels/{cached}", {"archived": False})
            return cached, "cached"
        by_date.pop(key, None)

    found = _find_in_channel(ch, name)
    if found:
        by_date[key] = found
        save_state(st)
        if not dry:
            d = _thread_ok(found, ch)
            if d and d.get("thread_metadata", {}).get("archived"):
                api("PATCH", f"/channels/{found}", {"archived": False})
        return found, "found"

    if dry:
        return f"(dry:{name})", "dry"

    code, d = api("POST", f"/channels/{ch}/threads",
                  {"name": name, "type": 11, "auto_archive_duration": 10080})
    if code in (200, 201) and isinstance(d, dict) and d.get("id"):
        by_date[key] = d["id"]
        save_state(st)
        return d["id"], "created"
    raise RuntimeError(f"thread create failed: {code} {str(d)[:200]}")


def chunks(text: str, limit: int = LIMIT) -> list[str]:
    out, buf = [], ""
    for line in text.splitlines(True):
        while len(line) > limit:
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:limit])
            line = line[limit:]
        if len(buf) + len(line) > limit:
            out.append(buf)
            buf = ""
        buf += line
    if buf:
        out.append(buf)
    return out or [""]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default=DEFAULT_CHANNEL)
    ap.add_argument("--date", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--text", default="")
    ap.add_argument("--file", default="")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args(argv[1:])

    date = a.date or dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d")

    body = a.text
    if a.file:
        with open(a.file) as f:
            body = f.read()
    if not body:
        body = sys.stdin.read()
    if not body.strip():
        print("post_daily: 빈 본문", file=sys.stderr)
        return 1
    if a.title:
        body = f"**{a.title}**\n\n{body}"

    try:
        tid, how = find_or_create_thread(a.channel, date, a.dry)
    except Exception as e:
        print(f"post_daily: {e}", file=sys.stderr)
        return 1

    if a.dry:
        print(f"dry: date={date} thread={tid} ({how}) len={len(body)}")
        return 0

    sent = 0
    for part in chunks(body):
        code, d = api("POST", f"/channels/{tid}/messages", {"content": part})
        if code not in (200, 201):
            print(f"post_daily: post failed {code} {str(d)[:300]}", file=sys.stderr)
            return 1
        sent += 1
    print(f"posted date={date} thread={tid} ({how}) messages={sent}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
