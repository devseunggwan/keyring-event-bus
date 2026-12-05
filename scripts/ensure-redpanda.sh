#!/usr/bin/env bash
# 레드판다 바이너리를 홈 트리에서 확보하고 /opt·PATH 에 연결한다.
#
# 왜: /opt 는 배포(VM 교체) 때마다 리셋된다. 예전에는 매번 .deb 를 dpkg -i 로
# 다시 설치했는데, 하루에 여러 번 배포가 일어나면 그때마다 수십 초가 들고
# 실패 지점도 늘었다. 이제 홈에 한 번 풀어 둔 트리(vendor/redpanda-root)를
# 쓰고 /opt/redpanda 와 /usr/local/bin/rpk 를 심링크로 다시 걸기만 한다.
#
# vendor/ 는 .gitignore 대상이다(바이너리 대용량). 없으면 공식 저장소에서 받는다.
set -euo pipefail
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
VENDOR="$ROOT/vendor/deb"
TREE="$ROOT/vendor/redpanda-root"
HOME_PREFIX="$TREE/opt/redpanda"

# 1) 홈 트리 확보 (없을 때만 .deb 에서 푼다)
if [[ ! -x "$HOME_PREFIX/libexec/redpanda" || ! -x "$HOME_PREFIX/bin/rpk" ]]; then
  echo "redpanda home tree missing; extracting from $VENDOR"
  if ! ls "$VENDOR"/*.deb >/dev/null 2>&1; then
    echo "no vendored .deb in $VENDOR; fetching from linux.pkg.redpanda.com" >&2
    mkdir -p "$VENDOR"
    BASE="https://linux.pkg.redpanda.com/apt/pool/redpanda-apt"
    curl -fsSL --max-time 300 -o "$VENDOR/redpanda_26.3.1-1_amd64_127c8e0df9560997b861c63b133d83c1.deb" \
      "$BASE/redpanda_26.3.1-1_amd64_127c8e0df9560997b861c63b133d83c1.deb" || { echo "download redpanda failed" >&2; exit 1; }
    curl -fsSL --max-time 300 -o "$VENDOR/redpanda-rpk_26.3.1-1_amd64_2f29e2a0627b0303eac3142df6530132.deb" \
      "$BASE/redpanda-rpk_26.3.1-1_amd64_2f29e2a0627b0303eac3142df6530132.deb" || { echo "download rpk failed" >&2; exit 1; }
    curl -fsSL --max-time 300 -o "$VENDOR/redpanda-tuner_26.3.1-1_amd64_3f711dc0c7393019eb789215ba2975d1.deb" \
      "$BASE/redpanda-tuner_26.3.1-1_amd64_3f711dc0c7393019eb789215ba2975d1.deb" || { echo "download tuner failed" >&2; exit 1; }
  fi
  rm -rf "$TREE"
  mkdir -p "$TREE"
  for f in "$VENDOR"/*.deb; do dpkg -x "$f" "$TREE"; done
fi

if [[ ! -x "$HOME_PREFIX/libexec/redpanda" ]]; then
  echo "redpanda home tree extract failed" >&2
  exit 1
fi

# 2) /opt/redpanda 를 홈 트리로 연결 (배포로 리셋되면 여기서 다시 걸린다)
if [[ -e /opt/redpanda && ! -L /opt/redpanda ]]; then
  mv /opt/redpanda "/opt/redpanda.pkgbak.$(date +%s)" 2>/dev/null || rm -rf /opt/redpanda
fi
ln -sfn "$HOME_PREFIX" /opt/redpanda

# 3) rpk 를 PATH 에 노출 (훅·크론이 bare `rpk` 를 부른다)
mkdir -p /usr/local/bin
ln -sfn /opt/redpanda/bin/rpk /usr/local/bin/rpk

# 4) 확인
if command -v rpk >/dev/null 2>&1 && [[ -x /opt/redpanda/libexec/redpanda ]]; then
  echo "redpanda ready (home tree): $(rpk version 2>/dev/null | head -1)"
  exit 0
fi
echo "redpanda setup failed" >&2
exit 1
