#!/usr/bin/env bash
# deploy.sh 재기동 레이스 수정 검증: health_check 의 폴링 재시도가
# (1) 일시적 미기동(몇 번째 시도에 성공)을 성공으로 판정하고
# (2) 제한 시간 내 계속 실패하면 실패로 판정하는지 확인한다.
#
# 2026-12-06 PR#12 배포에서, 브로커가 재기동 중일 때 한 번만 찍고 실패 판정해
# 정상 배포를 롤백한 결함을 막는 것이 목적.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

pass=0; fail=0
ok()  { echo "ok   - $1"; pass=$((pass+1)); }
bad() { echo "FAIL - $1"; fail=$((fail+1)); }

# deploy.sh 를 소스(직접 실행 가드 덕분에 본체는 안 돎).
# set -e 를 물려받지 않도록 별도 subshell 안에서 실행한다.
run_case() {
  # $1=기대(0 성공/1 실패) $2=설명 $3=HEALTH_TIMEOUT $4=HEALTH_INTERVAL $5=성공까지 걸리는 시도수(0=영영 실패)
  local expect="$1" desc="$2" tmo="$3" itv="$4" nth="$5"
  local out rc
  out="$(
    ROOT="$ROOT" HEALTH_TIMEOUT="$tmo" HEALTH_INTERVAL="$itv" NTH="$nth" bash -c '
      set +e
      source "$ROOT/scripts/deploy.sh" 2>/dev/null
      # 카운터 파일로 몇 번째 시도에 성공하는지 흉내낸다.
      _cfile="$(mktemp)"
      echo 0 > "$_cfile"
      _flaky() {
        local c; c=$(( $(cat "$_cfile") + 1 )); echo "$c" > "$_cfile"
        # NTH 가 0 이면 항상 실패, 아니면 NTH 번째에 성공.
        if [[ "${NTH:-0}" != "0" && "$c" -ge "${NTH}" ]]; then return 0; else return 1; fi
      }
      if _poll_until "flaky" _flaky; then echo "RESULT=ok"; else echo "RESULT=fail"; fi
      rm -f "$_cfile"
    '
  )"
  echo "$out" | grep -q "RESULT=ok" && rc=0 || rc=1
  if [[ "$rc" == "$expect" ]]; then ok "$desc"; else bad "$desc (expect=$expect got=$rc)"; fi
}

# 1) 3번째 시도에 성공 → 폴링이 성공으로 판정
run_case 0 "일시 미기동(3번째 시도 성공)을 성공으로 판정" 10 1 3
# 2) 영영 실패 → 짧은 제한 시간 뒤 실패 판정(롤백 대상)
run_case 1 "제한 시간 내 계속 실패하면 실패로 판정" 2 1 0
# 3) 1번째 시도에 성공 → 즉시 성공
run_case 0 "첫 시도에 성공하면 즉시 성공" 10 1 1

echo "----"
echo "RESULT: pass=$pass fail=$fail"
[[ "$fail" -eq 0 ]] || exit 1
