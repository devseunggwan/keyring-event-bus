#!/usr/bin/env python3
"""즉시 청소 1회 — 새 규칙(앵커 동반 삭제 + 접두/고아 스레드 정리)으로 쌓인 잔여물을 지운다.
다른 시스템 스레드는 parent 화이트리스트로 제외. 모든 삭제 응답 코드를 로그로 남긴다.
"""
import importlib.util
import os
from pathlib import Path

def _bus_root() -> str:
    """Harness root: KEYRING_BUS_ROOT if set, else the checkout this file lives in."""
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
spec = importlib.util.spec_from_file_location("bridge", os.path.join(ROOT, "scripts", "discord_bridge.py"))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

st = b.load_state()
ch = st["channel_id"]
guild = b.GUILD or st.get("guild_id")

# 봇 id
code, me = b.api("GET", "/users/@me")
bot_id = (me or {}).get("id") if isinstance(me, dict) else None
print(f"=== channel {ch} guild {guild} bot {bot_id} ===")

# 1) 다른 시스템 스레드 먼저 기록(증명용)
code, data = b.api("GET", f"/guilds/{guild}/threads/active")
threads = (data or {}).get("threads", []) if isinstance(data, dict) else []
others = [t for t in threads if str(t.get("parent_id")) != str(ch)]
ours = [t for t in threads if str(t.get("parent_id")) == str(ch)]
print(f"active threads total={len(threads)} ours(parent=q-keyring)={len(ours)} other-system={len(others)}")
print("OTHER-SYSTEM (보존 대상) ids:", sorted(t["id"] for t in others))

# 2) 채널 메시지 스윕(force: 나이 무시, 우리 흔적만) + 고아 스레드 정리 포함
print("\n--- channel sweep (force) ---")
b.sweep_parent_channel(st, bot_id, force=True)

# 3) 결과
code, data2 = b.api("GET", f"/guilds/{guild}/threads/active")
threads2 = (data2 or {}).get("threads", []) if isinstance(data2, dict) else []
others2 = sorted(t["id"] for t in threads2 if str(t.get("parent_id")) != str(ch))
print(f"\nAFTER active total={len(threads2)} other-system={len(others2)}")
print("OTHER-SYSTEM ids after:", others2)
print("OTHER-SYSTEM unchanged:", others2 == sorted(t["id"] for t in others))
