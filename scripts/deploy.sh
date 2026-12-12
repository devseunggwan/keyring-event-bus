#!/usr/bin/env bash
# deploy.sh — 레포(main)를 로컬 운영 트리로 배포한다.
#
# 운영 정본 = 레포 `devseunggwan/keyring-event-bus`. main 머지가 곧 정본이다.
# 이 스크립트는 그 정본을 로컬 운영 트리(기본 ~/workspace/orchestrator)로 반영하고,
# 재기동 → 헬스체크 → (실패 시) 롤백까지 한 번에 한다.
#
# 상태 파일(state/·logs/·redpanda-data/·vendor/)은 절대 덮어쓰지 않는다.
# 멱등: 여러 번 돌려도 안전하다(같은 ref 면 파일이 그대로, 재기동은 이미 떠 있으면 건너뜀).
#
# 사용:
#   scripts/deploy.sh                 # origin/main 배포
#   scripts/deploy.sh --ref <sha|ref> # 특정 커밋/태그 배포
#   scripts/deploy.sh --check         # 프리플라이트·계획만(쓰기 없음)
#   scripts/deploy.sh --rollback      # 직전 스냅샷으로 되돌리고 재기동
#   scripts/deploy.sh --repo <dir> --target <dir>
set -euo pipefail

# ── 승인 게이트(2026-12-12 승관님 "무조건 디스코드 스레드로") ─────────────────
# 배포는 되돌리기 어려운 행동이라 디스코드 스레드 승인 없이는 실행하지 않는다.
# --check(프리플라이트)·--rollback(장애 복구)은 승인 대상이 아니다.
# praxis 원칙: 게이트에는 에이전트가 붙일 수 있는 우회 스위치를 두지 않는다.
# 범위 밖으로 두는 것(--check 프리플라이트, --rollback 장애 복구)만 예외다.
# 소스(source)해서 함수만 쓰는 경우(테스트)는 실행이 아니다 — 게이트 대상 아님.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
case " $* " in
  *" --check "*|*" --rollback "*) ;;
  *)
    TARGET_KEY="${KEYRING_DEPLOY_TARGET:-$HOME/workspace/orchestrator}"
    if ! python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/approval_gate.py" \
          check deploy "$TARGET_KEY" >/tmp/keyring_approval_deploy.json 2>&1; then
      echo "배포 차단: 디스코드 스레드 승인이 없습니다." >&2
      cat /tmp/keyring_approval_deploy.json >&2 || true
      echo "승인 질문은 q-keyring 스레드에 올렸습니다. 답이 오면 다시 실행하세요." >&2
      exit 2
    fi
    ;;
esac
fi

REPO="${KEYRING_DEPLOY_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
# 게이트(approval_gate.py)는 대상 경로를 realpath 로 정규화해 승인을 찾는다. 배포도
# 같은 값을 써야 `~/workspace/orchestrator` 승인이 다른 트리에 쓰이지 않는다(리뷰 지적).
TARGET="${KEYRING_DEPLOY_TARGET:-$HOME/workspace/orchestrator}"
TARGET="$(python3 -c 'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$TARGET")"
REF="origin/main"
MODE="deploy"           # deploy | check | rollback
SNAP_ROOT_NAME="state/deploy" # $TARGET/state/deploy (런타임 영역, .gitignore 대상)

# 덮어쓰면 안 되는 런타임 디렉터리/파일(레포에 없거나, 있어도 운영 상태)
PROTECT=(state logs redpanda-data redpanda-coredump vendor notes .git .env)

log()  { printf '[deploy] %s\n' "$*"; }
warn() { printf '[deploy][warn] %s\n' "$*" >&2; }
die()  { printf '[deploy][fail] %s\n' "$*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref)       REF="${2:?}"; shift 2 ;;
    --repo)      REPO="${2:?}"; shift 2 ;;
    --target)    TARGET="${2:?}"
                 TARGET="$(python3 -c 'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$TARGET")"
                 shift 2 ;;
    --check)     MODE="check"; shift ;;
    --rollback)  MODE="rollback"; shift ;;
    -h|--help)   sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *)           die "알 수 없는 인자: $1" ;;
  esac
done

SNAP_DIR="$TARGET/$SNAP_ROOT_NAME"
CUR_SHA_FILE="$SNAP_DIR/current_sha"
CUR_SNAP_FILE="$SNAP_DIR/current_snapshot"

# ---------- 프리플라이트 ----------
preflight() {
  [[ -d "$REPO/.git" ]] || die "레포가 아님: $REPO"
  command -v git >/dev/null   || die "git 없음"
  command -v rsync >/dev/null || die "rsync 없음"
  command -v python3 >/dev/null || die "python3 없음"
  command -v jq >/dev/null    || die "jq 없음"
  [[ -d "$TARGET" ]] || die "운영 트리 없음: $TARGET"
  log "repo=$REPO"
  log "target=$TARGET"
}

# 의존성·경로 확인
check_deps() {
  # redpanda 바이너리는 ensure-redpanda.sh 가 홈 트리에서 보장한다(여기선 존재만 안내).
  if ! command -v rpk >/dev/null 2>&1; then
    warn "rpk 가 PATH 에 없음 — 배포 중 ensure-redpanda.sh 가 연결한다"
  fi
  local tok="$HOME/.config/keyring/discord_bot.env"
  [[ -f "$tok" ]] || warn "디스코드 토큰 파일 없음($tok) — 브리지 기동이 실패할 수 있다"
  [[ -x "$TARGET/scripts/ensure-redpanda.sh" || -x "$TARGET/scripts/start-all.sh" ]] \
    || warn "start 스크립트가 아직 없음(첫 배포면 정상)"
}

# ---------- 스냅샷 / 롤백 ----------
take_snapshot() {
  local ts; ts="$(date +%Y%m%d_%H%M%S)"
  local dst="$SNAP_DIR/snapshots/$ts"
  mkdir -p "$dst"
  # 운영 코드 디렉터리만 복사(state/logs/vendor 는 제외 — 보호 대상이자 대용량)
  for d in scripts bin conf docs skills hooks; do
    [[ -e "$TARGET/$d" ]] && rsync -a "$TARGET/$d" "$dst/" 2>/dev/null || true
  done
  # 최상위 문서(있으면)
  for f in README.md VERSION ROUTER.md SESSION_START.md .env.example .gitignore; do
    [[ -e "$TARGET/$f" ]] && cp -a "$TARGET/$f" "$dst/" 2>/dev/null || true
  done
  printf '%s' "$dst" > "$CUR_SNAP_FILE"
  log "스냅샷 저장: $dst"
}

restore_snapshot() {
  local snap
  snap="$(cat "$CUR_SNAP_FILE" 2>/dev/null || true)"
  [[ -n "$snap" && -d "$snap" ]] || die "복원할 스냅샷이 없음"
  log "스냅샷 복원: $snap"
  # 현재 코드 디렉터리를 지우고 스냅샷으로 되돌린다.
  # 스냅샷에 없던 디렉터리(예: 배포가 새로 만든 scripts/)는 제거해 배포 전 레이아웃으로 되돌린다.
  for d in scripts bin conf docs skills hooks; do
    if [[ -e "$snap/$d" ]]; then
      rm -rf "${TARGET:?}/$d"
      rsync -a "$snap/$d" "$TARGET/"
    else
      # 스냅샷에 없는 디렉터리는 배포가 추가한 것일 수 있으니 제거(원래 레이아웃 복원).
      rm -rf "${TARGET:?}/$d"
    fi
  done
  for f in README.md VERSION ROUTER.md SESSION_START.md .env.example .gitignore; do
    [[ -e "$snap/$f" ]] && cp -a "$snap/$f" "$TARGET/" 2>/dev/null || true
  done
}

# ---------- 동기화 ----------
# 레포 ref 의 트리를 임시로 풀어 운영 트리로 반영한다.
# - git archive 를 써서 작업트리 HEAD 를 움직이지 않는다(다른 채팅이 같은 체크아웃을 써도 안전).
# - --delete 는 쓰지 않는다: 운영 트리의 비레포 파일(ROUTER.md 등)·런타임 디렉터리를 지우지 않기 위해.
sync_from_ref() {
  local sha; sha="$(git -C "$REPO" rev-parse --verify "$REF^{commit}")" || die "ref 해석 실패: $REF"
  log "배포 대상 커밋: $sha ($(git -C "$REPO" log -1 --format='%s' "$sha"))"
  local tmp; tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' RETURN
  git -C "$REPO" archive "$sha" | tar -x -C "$tmp" || die "아카이브 추출 실패"

  # 보호 디렉터리는 tmp 에도 없지만, 만약을 위해 제외 규칙을 명시한다.
  local excl=()
  for p in "${PROTECT[@]}"; do excl+=(--exclude "/$p"); done
  # 런타임 잡파일
  excl+=(--exclude '__pycache__' --exclude '*.pyc' --exclude '*.pid' --exclude '*.log')

  # 레포가 온전히 소유하는 하위 디렉터리는 --delete 로 stale 파일까지 정리한다(드리프트 방지).
  # 그 밖의 운영 트리 파일(ROUTER.md·SESSION_START.md·notes/ 등)은 건드리지 않는다.
  local owned_dirs=(scripts hooks docs conf skills tests)
  local d
  for d in "${owned_dirs[@]}"; do
    if [[ -d "$tmp/$d" ]]; then
      mkdir -p "$TARGET/$d"
      rsync -a --delete "${excl[@]}" "$tmp/$d/" "$TARGET/$d/" || die "동기화 실패: $d"
    fi
  done

  # 그 밖의 레포 최상위 파일·디렉터리(README, VERSION, LICENSE, .env.example 등)는
  # 비파괴로 복사한다(--delete 없음). 운영 트리 고유 파일을 지우지 않기 위해.
  local top_excl=("${excl[@]}")
  for d in "${owned_dirs[@]}"; do top_excl+=(--exclude "/$d"); done
  rsync -a "${top_excl[@]}" "$tmp/" "$TARGET/" || die "동기화 실패(최상위)"
  log "동기화 완료 → $TARGET"

  # bin/scripts 호환: 라이브 훅·systemd 가 bin/ 를 부른다. bin 을 scripts 심링크로 맞춘다.
  reconcile_bin
  printf '%s' "$sha" > "$CUR_SHA_FILE"
}

reconcile_bin() {
  # 레포는 scripts/ 를 쓴다. 운영 트리의 기존 bin/ 는 라이브 참조 호환용 심링크로 바꾼다.
  if [[ -e "$TARGET/scripts" ]]; then
    if [[ -L "$TARGET/bin" ]]; then
      # 이미 심링크면 대상만 확인
      [[ "$(readlink "$TARGET/bin")" == "scripts" ]] || ln -sfn scripts "$TARGET/bin"
    elif [[ -d "$TARGET/bin" ]]; then
      # 실제 디렉터리(레거시) → 스냅샷에 이미 보관됨. 심링크로 교체.
      mv "$TARGET/bin" "$SNAP_DIR/legacy-bin.$(date +%s)" 2>/dev/null || rm -rf "${TARGET:?}/bin"
      ln -sfn scripts "$TARGET/bin"
      log "bin/ → scripts/ 심링크로 교체(라이브 호환)"
    fi
  fi
}

# ---------- 재기동 + 헬스체크 ----------
# 재기동 레이스 방지용 대기 정책.
# 레드판다가 내려간 뒤 다시 뜨는 데 몇 초 걸리므로, stop 직후 곧바로 건강검진하면
# 아직 안 뜬 브로커를 보고 '실패'로 오판한다(2026-12-06 PR#12 배포에서 실제 발생).
# 그래서 (1) 재기동 뒤 브로커가 뜰 때까지 명시적으로 기다리고, (2) health_check 는
# 한 번 찍고 끝내지 않고 폴링으로 재확인한다. 진짜 실패(제한 시간 내 안 뜸)만 실패.
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-60}"   # 초
HEALTH_INTERVAL="${HEALTH_INTERVAL:-2}"  # 초

# 조건 명령이 성공할 때까지 최대 HEALTH_TIMEOUT 초 폴링. 성공하면 0, 시간 초과면 1.
_poll_until() {
  local desc="$1"; shift
  local deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
  local attempt=0
  while :; do
    attempt=$((attempt + 1))
    if "$@" >/dev/null 2>&1; then
      log "wait: ${desc} 준비됨 (${attempt}회, ${HEALTH_INTERVAL}s 간격)"
      return 0
    fi
    if (( $(date +%s) >= deadline )); then
      warn "wait: ${desc} ${HEALTH_TIMEOUT}초 내 준비 안 됨 (${attempt}회 시도)"
      return 1
    fi
    sleep "$HEALTH_INTERVAL"
  done
}

_broker_healthy() { timeout 8 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; }
_bridge_alive()   { systemctl is-active --quiet praxis-discord-bridge 2>/dev/null \
                      || pgrep -f "discord_bridge.py" >/dev/null 2>&1; }

restart_all() {
  local force="${1:-0}"
  export RPK_BROKERS="127.0.0.1:9092"
  # 코드가 바뀐 배포(force=1)라면, 실행 중인 장수 프로세스가 옛 코드를 메모리에 들고 있을 수 있다.
  # start-all.sh 는 '이미 실행 중'이면 건너뛰므로, 파일만 갱신되고 실제 동작은 안 바뀌는 함정이 있다.
  # 그래서 force 면 유닛을 먼저 내려 start-all.sh 가 실제로 새 코드로 재기동하게 한다.
  if [[ "$force" == "1" ]]; then
    log "코드 변경 감지 → 장수 프로세스 강제 재기동(옛 코드 메모리 방지)"
    systemctl stop praxis-discord-bridge 2>/dev/null || true
    systemctl stop praxis-redpanda 2>/dev/null || true
    sleep 2
  fi
  if [[ -x "$TARGET/scripts/start-all.sh" ]]; then
    ( cd "$TARGET" && KEYRING_BUS_ROOT="$TARGET" "$TARGET/scripts/start-all.sh" ) \
      || { warn "start-all.sh 실패"; return 1; }
  else
    die "start-all.sh 없음: $TARGET/scripts/start-all.sh"
  fi
  # start-all.sh 는 start-redpanda.sh 를 부르지만, 그 스크립트가 'healthy' 를 찍는 시점과
  # 실제 rpk cluster health 가 true 가 되는 시점 사이에 약간의 지연이 있을 수 있다.
  # health_check 폴링과 별개로, 재기동 직후 브로커 준비를 한 번 더 명시적으로 기다린다.
  _poll_until "broker" _broker_healthy || true
}

health_check() {
  local ok=0
  export RPK_BROKERS="127.0.0.1:9092"

  # 1) 브로커 healthy — 폴링 재확인(일시적 미기동을 영구 실패로 오판하지 않는다)
  if _poll_until "broker healthy" _broker_healthy; then
    log "health: broker healthy ✓"
  else
    warn "health: broker NOT healthy ✗"; ok=1
  fi

  # 2) 브리지 alive (systemd 유닛 또는 프로세스) — 폴링 재확인
  if _poll_until "discord bridge alive" _bridge_alive; then
    log "health: discord bridge alive ✓"
  else
    warn "health: discord bridge DOWN ✗"; ok=1
  fi

  # 3) 훅 로드(정의 중 enabled 가 있고, 폴 스케줄이 최근에 갱신됨)
  local defs="$HOME/hooks/definitions" sched="$HOME/hooks/runtime/poll-schedule"
  if [[ -d "$defs" ]]; then
    local enabled; enabled="$(grep -l '"enabled": true' "$defs"/*.json 2>/dev/null | wc -l | tr -d ' ')"
    local fresh=0
    if [[ -d "$sched" ]]; then
      fresh="$(find "$sched" -name '*.json' -mmin -5 2>/dev/null | wc -l | tr -d ' ')"
    fi
    if [[ "${enabled:-0}" -gt 0 ]]; then
      log "health: hooks enabled=${enabled}, recent-polls(5m)=${fresh} ✓"
      [[ "${fresh:-0}" -eq 0 ]] && warn "health: 5분 내 폴 갱신 없음 — 훅이 멈췄을 수 있음(경고)"
    else
      warn "health: enabled 훅 정의를 못 찾음 ✗"; ok=1
    fi
  else
    warn "health: 훅 정의 디렉터리 없음($defs) — 훅은 런타임이 관리(경고)"
  fi

  return "$ok"
}

# ---------- 모드별 실행 ----------
# 소스해서 함수 단위로 테스트할 수 있도록, 직접 실행일 때만 본체를 돌린다.
if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
  return 0 2>/dev/null || exit 0
fi

preflight
check_deps

case "$MODE" in
  check)
    log "--check: 프리플라이트 통과. 배포 계획:"
    git -C "$REPO" fetch -q origin 2>/dev/null || true
    plan_sha="$(git -C "$REPO" rev-parse --verify "$REF^{commit}" 2>/dev/null || echo '(해석 실패)')"
    log "  ref=$REF → $plan_sha"
    log "  target=$TARGET"
    log "  보호(덮어쓰지 않음): ${PROTECT[*]}"
    log "  현재 배포 SHA: $(cat "$CUR_SHA_FILE" 2>/dev/null || echo '(없음)')"
    exit 0
    ;;

  rollback)
    log "롤백 시작"
    restore_snapshot
    reconcile_bin
    if restart_all && health_check; then
      log "롤백 완료 — 이전 스냅샷으로 되돌리고 헬스체크 통과"
      exit 0
    else
      die "롤백 후 헬스체크 실패 — 수동 복구 필요(docs/DEPLOY.md 참고)"
    fi
    ;;

  deploy)
    git -C "$REPO" fetch -q origin 2>/dev/null || warn "git fetch 실패(오프라인?) — 로컬 ref 사용"
    PREV_SHA="$(cat "$CUR_SHA_FILE" 2>/dev/null || true)"
    take_snapshot
    sync_from_ref
    NEW_SHA="$(cat "$CUR_SHA_FILE" 2>/dev/null || true)"
    # 코드가 바뀌었으면 강제 재기동(옛 코드가 메모리에 남지 않게). 같으면 멱등 재기동.
    local_force=0
    [[ "$PREV_SHA" != "$NEW_SHA" ]] && local_force=1
    if restart_all "$local_force" && health_check; then
      log "배포 성공 — $NEW_SHA 기동·헬스체크 통과 (prev=$PREV_SHA, force=$local_force)"
      # 실행 원장: 승인된 배포가 실제로 끝났음을 남긴다.
      python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/approval_gate.py" \
        done deploy "${TARGET_KEY:-${KEYRING_DEPLOY_TARGET:-$HOME/workspace/orchestrator}}" \
        --result "deploy ok $NEW_SHA" >/dev/null 2>&1 || true
      exit 0
    else
      warn "배포 후 헬스체크 실패 → 자동 롤백"
      restore_snapshot
      reconcile_bin
      if restart_all 1 && health_check; then
        die "배포 실패, 롤백으로 이전 상태 복구함"
      else
        die "배포·롤백 모두 실패 — 수동 복구 필요(docs/DEPLOY.md)"
      fi
    fi
    ;;
esac
