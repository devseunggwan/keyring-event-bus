#!/usr/bin/env bash
# cron_task.py E2E — 예약 작업 → orchestration.tasks 글루 검증.
#
# 1) --dry-run payload 검증(브로커 불필요): task_id 규칙·필수 필드·lane·goal 주입.
# 2) 브로커가 살아 있으면 임시 토픽(orchestration.tasks.e2e.<pid>)에 실제로 발행해
#    produce 된 레코드의 payload 가 올바른지 확인한다. 라이브 토픽/상태는 건드리지 않는다.
set -uo pipefail
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CT="$ROOT/scripts/cron_task.py"

pass=0; fail=0
check() { if [[ "$2" == "$3" ]]; then echo "PASS | $1 | expected=$2 actual=$3"; pass=$((pass+1));
  else echo "FAIL | $1 | expected=$2 actual=$3"; fail=$((fail+1)); fi; }

# ---- 1) dry-run payload 검증 (브로커 불필요) ----
OUT="$(KEYRING_BUS_ROOT="$ROOT" python3 "$CT" \
  --job-id repo-pr-triage --title "레포 열린 PR 정리" --lane ops \
  --body "열린 PR 을 점검한다" --now 202612060900 --dry-run 2>/dev/null)"
rc=$?
check "dry-run exit 0" "0" "$rc"

j() { printf '%s' "$OUT" | jq -r "$1"; }
check "task_id 규칙" "cron-repo-pr-triage-202612060900" "$(j '.task_id')"
check "title" "레포 열린 PR 정리" "$(j '.title')"
check "lane" "ops" "$(j '.lane')"
check "source=cron" "cron" "$(j '.source')"
check "job_id" "repo-pr-triage" "$(j '.job_id')"
check "goal=body" "열린 PR 을 점검한다" "$(j '.goal')"
check "context.goal 주입" "열린 PR 을 점검한다" "$(j '.context.goal')"
check "context.source 주입" "cron" "$(j '.context.source')"
check "decision_points=[]" "0" "$(j '.decision_points | length')"

# 잘못된 lane 은 인자 오류(2)로 거부되어야 한다.
KEYRING_BUS_ROOT="$ROOT" python3 "$CT" --job-id x --title y --lane bogus --dry-run >/dev/null 2>&1
check "invalid lane 거부" "2" "$?"

# ---- 2) 라이브 발행 검증 (브로커 살아 있을 때만) ----
if timeout 5 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; then
  TOPIC="orchestration.tasks.e2e.$$"
  trap 'rpk topic delete "$TOPIC" >/dev/null 2>&1 || true' EXIT
  if ! rpk topic create "$TOPIC" -p 1 >/dev/null 2>&1; then
    echo "FAIL | topic create 실패"; fail=$((fail+1))
  else
    POUT="$(KEYRING_BUS_ROOT="$ROOT" python3 "$CT" \
      --job-id live-check --title "라이브 발행 확인" --lane research \
      --now 202612061111 --topic "$TOPIC" 2>/dev/null)"
    check "live produce exit 0" "0" "$?"
    # 발행된 레코드를 읽어 payload 를 확인.
    REC="$(timeout 10 rpk topic consume "$TOPIC" --offset start -n 1 --format json 2>/dev/null \
      | jq -r '.value | (if type=="string" then fromjson else . end)')"
    rj() { printf '%s' "$REC" | jq -r "$1"; }
    check "live task_id" "cron-live-check-202612061111" "$(rj '.task_id')"
    check "live lane" "research" "$(rj '.lane')"
    check "live title" "라이브 발행 확인" "$(rj '.title')"
    check "live source" "cron" "$(rj '.source')"
  fi
else
  echo "broker down — skipping live publish check"
fi

echo "cron_task_e2e: pass=$pass fail=$fail"
[[ "$fail" -eq 0 ]]
