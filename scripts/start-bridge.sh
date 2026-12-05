#!/usr/bin/env bash
# 디스코드 결정 브리지 실행 래퍼.
# start-redpanda.sh 와 같은 이유로 systemd 과도 유닛으로 띄운다. 셸 백그라운드로
# 띄우면 도구 호출 임시 cgroup 이 정리될 때 브리지도 같이 죽는다.
# 토큰은 파일에서 읽어 systemd --setenv 로만 넘기고 로그·출력에 남기지 않는다.
set -euo pipefail
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
LOG="$ROOT/logs/discord_bridge.log"
UNIT="praxis-discord-bridge"
PIDFILE="$ROOT/state/discord_bridge.pid"
TOKEN_FILE="$HOME/.config/keyring/discord_bot.env"
mkdir -p "$ROOT/state" "$ROOT/logs"

if pgrep -f "python3 $ROOT/scripts/discord_bridge.py" >/dev/null 2>&1; then
  echo "discord bridge: already running"
  exit 0
fi

if systemctl is-active --quiet "$UNIT" 2>/dev/null; then
  echo "discord bridge: already running systemd unit $UNIT"
  exit 0
fi

if [[ ! -f "$TOKEN_FILE" ]]; then
  echo "discord bridge: token file missing ($TOKEN_FILE)" >&2
  exit 3
fi

BOT_TOKEN="$(grep -m1 '^DISCORD_BOT_TOKEN=' "$TOKEN_FILE" | cut -d= -f2- || true)"
GUILD_ID="$(grep -m1 '^DISCORD_GUILD_ID=' "$TOKEN_FILE" | cut -d= -f2- || true)"
ASK_USER_ID="$(grep -m1 '^DISCORD_ASK_USER_ID=' "$TOKEN_FILE" | cut -d= -f2- || true)"

if [[ -z "$BOT_TOKEN" ]]; then
  echo "discord bridge: DISCORD_BOT_TOKEN empty in $TOKEN_FILE" >&2
  exit 3
fi

cd "$ROOT"

# 브리지는 discord.com 게이트웨이에 붙으려면 egress 프록시가 필요하고,
# websockets 는 사용자 site-packages 에 있다. systemd 유닛은 셸 환경을 물려받지
# 않으므로 필요한 값만 600 권한 env 파일로 넘긴다(프록시 주소에 자격 증명이 있어
# 유닛 Environment 로 직접 넘기지 않는다).
ENV_FILE="$HOME/.config/keyring/orchestrator_proxy.env"
umask 077
{
  echo "HOME=$HOME"
  echo "PYTHONPATH=$HOME/.local/lib/python3.12/site-packages"
  for v in HTTPS_PROXY https_proxy HTTP_PROXY http_proxy ALL_PROXY all_proxy NO_PROXY no_proxy; do
    val="${!v:-}"
    [[ -n "$val" ]] && echo "$v=$val"
  done
} > "$ENV_FILE"
chmod 600 "$ENV_FILE"

systemd-run --unit="$UNIT" --collect --quiet \
  --property=StandardOutput=append:"$LOG" \
  --property=StandardError=append:"$LOG" \
  --property=WorkingDirectory="$ROOT" \
  --property=Restart=always \
  --property=RestartSec=10 \
  --property=EnvironmentFile="$ENV_FILE" \
  --setenv=DISCORD_BOT_TOKEN="$BOT_TOKEN" \
  --setenv=DISCORD_GUILD_ID="$GUILD_ID" \
  --setenv=DISCORD_ASK_USER_ID="$ASK_USER_ID" \
  --setenv=RPK_BROKERS="127.0.0.1:9092" \
  python3 "$ROOT/scripts/discord_bridge.py"

systemctl show -p MainPID --value "$UNIT" > "$PIDFILE" 2>/dev/null || true
echo "discord bridge: started systemd unit $UNIT pid $(cat "$PIDFILE" 2>/dev/null)"
