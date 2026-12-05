#!/usr/bin/env bash
# 오케스트레이터 전체 기동: 레드판다 + 디스코드 브리지.
# VM 교체 뒤 이 스크립트 하나로 원상복구된다. 이미 떠 있으면 건너뛴다.
set -euo pipefail
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
mkdir -p "$ROOT/logs" "$ROOT/state"

export RPK_BROKERS="127.0.0.1:9092"

# 1) 레드판다
if ! timeout 5 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; then
  "$ROOT/scripts/start-redpanda.sh" || { echo "redpanda failed"; exit 1; }
else
  echo "redpanda: already healthy"
fi

# 2) 디스코드 브리지 (토큰은 파일에서 읽어 환경으로만 넘긴다)
if pgrep -f "python3 $ROOT/scripts/discord_bridge.py" >/dev/null; then
  echo "discord bridge: already running"
  exit 0
fi

TOKEN_FILE="$HOME/.config/keyring/discord_bot.env"
if [[ ! -f "$TOKEN_FILE" ]]; then
  echo "discord bridge: token file missing ($TOKEN_FILE)" >&2
  exit 3
fi

cd "$ROOT"
setsid env \
  DISCORD_BOT_TOKEN="$(grep -m1 '^DISCORD_BOT_TOKEN=' "$TOKEN_FILE" | cut -d= -f2-)" \
  DISCORD_GUILD_ID="$(grep -m1 '^DISCORD_GUILD_ID=' "$TOKEN_FILE" | cut -d= -f2-)" \
  DISCORD_ASK_USER_ID="$(grep -m1 '^DISCORD_ASK_USER_ID=' "$TOKEN_FILE" | cut -d= -f2- || true)" \
  RPK_BROKERS="127.0.0.1:9092" \
  python3 "$ROOT/scripts/discord_bridge.py" >> "$ROOT/logs/discord_bridge.log" 2>&1 < /dev/null &
echo "discord bridge: started pid $!"
