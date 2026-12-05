#!/usr/bin/env bash
# 오케스트레이션 라우터 (Redpanda 기반)
# 사용법:
#   router.sh publish-task '<json>'      작업 단위를 orchestration.tasks 에 넣는다
#   router.sh publish-decision '<json>'  결정 답을 orchestration.decisions 에 넣는다
#   router.sh publish-request '<json>'   결정 질문을 orchestration.decision_requests 에 넣는다(디스코드 스레드로 게시됨)
#   router.sh publish-result '<json>'    작업 결과를 orchestration.results 에 넣는다
#   router.sh tail <topic> <n>           최근 n개 읽기
#   router.sh pending-tasks              아직 처리 안 된 작업 수(파일 워터마크 기준)
set -euo pipefail

export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="$HOME/workspace/orchestrator"
STATE="$ROOT/state"

cmd="${1:-}"; shift || true

case "$cmd" in
  publish-task)
    printf '%s' "${1:?json required}" | rpk topic produce orchestration.tasks -f '%v' >/dev/null
    ;;
  publish-decision)
    printf '%s' "${1:?json required}" | rpk topic produce orchestration.decisions -f '%v' >/dev/null
    ;;
  publish-request|publish-decision-request)
    printf '%s' "${1:?json required}" | rpk topic produce orchestration.decision_requests -f '%v' >/dev/null
    ;;
  publish-result)
    printf '%s' "${1:?json required}" | rpk topic produce orchestration.results -f '%v' >/dev/null
    ;;
  tail)
    topic="${1:?topic required}"; n="${2:-5}"
    timeout 15 rpk topic consume "$topic" --offset end -n "$n" --format json 2>/dev/null | jq -r '.value'
    ;;
  count)
    topic="${1:?topic required}"
    timeout 15 rpk topic consume "$topic" --offset start --format json 2>/dev/null | jq -s 'length'
    ;;
  *)
    echo "unknown command: $cmd" >&2; exit 2;;
esac
