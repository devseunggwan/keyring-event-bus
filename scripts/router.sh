#!/usr/bin/env bash
# 오케스트레이션 라우터 (Redpanda 기반)
# 사용법:
#   router.sh publish-task '<json>'      작업 단위를 orchestration.tasks 에 넣는다
#   router.sh publish-dispatch '<json>'  배분 이벤트를 orchestration.dispatch 에 넣는다
#   router.sh publish-chat-event '<json>' 사이드 채팅 생애 이벤트를 orchestration.chat_events 에 넣는다
#   router.sh publish-decision '<json>'  결정 답을 orchestration.decisions 에 넣는다
#   router.sh publish-request '<json>'   결정 질문을 orchestration.decision_requests 에 넣는다(디스코드 스레드로 게시됨)
#   router.sh publish-result '<json>'    작업 결과를 orchestration.results 에 넣는다
#       결과 스키마: task_id, status, summary, detail, needs_user, next_action, decisions ...
#       · summary = 제목·요지(스레드 제목과 embed 첫 줄에 쓰인다). 짧게.
#       · detail  = 긴 보고 본문. summary 뒤에 이어 붙어 Discord 스레드에 전부 실린다
#                   (4096자 넘으면 여러 embed 로 나뉜다). 상세는 여기에 넣어라.
#   router.sh ask '<json>'               결정 질문을 v2 필드로 올린다(request_id 자동 생성, stdout 으로 id 출력)
#   router.sh tail <topic> <n>           최근 n개 읽기
#   router.sh count <topic>              전체 레코드 수
#
#   --- 채팅 생애/배분 원자화 (빈 세션 방지) ---
#   router.sh chat-created <task_id> <chat_id>       chat_create 직후 created 이벤트 발행
#   router.sh chat-dispatched <task_id> <chat_id>    브리프 전달 확인 뒤 dispatched 이벤트 발행
#   router.sh chat-closed <task_id> <chat_id>        정상 정리 시 closed 이벤트 발행
#   router.sh chat-abandoned <task_id> <chat_id>     브리프 실패로 채팅 지운 경우 abandoned 발행
#   router.sh record-dispatch <task_id> <chat_id>    검증 게이트: 브리프 전달 확인 뒤에만 기록(--verified 필수)
#
#   --- 크론 → 버스 글루 (scripts/cron_task.py) ---
#   router.sh cron-task --job-id <id> --title <t> --lane <l> [--body ...] [--dry-run]
#       예약 작업이 orchestration.tasks 에 task 를 발행한다. task_id=cron-<job>-<YYYYMMDDHHMM>.
#       ⚠️ 인프라 복구 크론은 이 경로를 쓰지 말 것(버스가 죽으면 교착). docs/OPERATIONS.md 참고.
#
# 발행 시 task_id 가 있으면 그 값을 레코드 키로 써서 같은 작업의 이벤트가 같은 파티션에 순서대로 들어간다.
set -euo pipefail

export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="${KEYRING_BUS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

cmd="${1:-}"; shift || true

# json 에서 .task_id (없으면 .request_id) 를 키로 뽑는다. 없으면 빈 문자열(랜덤 파티션).
_key_of() {
  local j="$1"
  printf '%s' "$j" | jq -r '(.task_id // .request_id // empty) | tostring' 2>/dev/null || true
}

# 토픽에 json 을 produce 한다. 키가 있으면 -k 로 넣는다.
_produce() {
  local topic="$1" j="$2" k
  k="$(_key_of "$j")"
  if [[ -n "$k" ]]; then
    printf '%s' "$j" | rpk topic produce "$topic" -k "$k" -f '%v' >/dev/null
  else
    printf '%s' "$j" | rpk topic produce "$topic" -f '%v' >/dev/null
  fi
}

case "$cmd" in
  publish-task)
    _produce orchestration.tasks "${1:?json required}"
    ;;
  publish-dispatch)
    _produce orchestration.dispatch "${1:?json required}"
    ;;
  publish-chat-event)
    _produce orchestration.chat_events "${1:?json required}"
    ;;
  publish-decision)
    _produce orchestration.decisions "${1:?json required}"
    ;;
  publish-request|publish-decision-request)
    _produce orchestration.decision_requests "${1:?json required}"
    ;;
  publish-result)
    # 멱등성 게이트: 같은 task_id 로 done 결과가 이미 발행됐으면 순수 중복을 건너뛴다.
    # 상태가 바뀌는 재발행(done 이 아님, 또는 이전이 done 아님)은 통과시킨다.
    # 게이트 오류는 결과를 막지 않는다(항상 발행 쪽으로 안전).
    _res_json="${1:?json required}"
    _grc=0
    python3 "$ROOT/scripts/publish_result_guard.py" check "$_res_json" || _grc=$?
    if [[ "$_grc" -eq 10 ]]; then
      # 순수 중복(done → done) — 발행하지 않는다.
      echo "publish-result: skipped (duplicate done for task_id)" >&2
    else
      # 허용(0) 또는 게이트 자체 오류 — 결과를 잃지 않도록 발행한다.
      _produce orchestration.results "$_res_json"
      python3 "$ROOT/scripts/publish_result_guard.py" commit "$_res_json" || true
    fi
    ;;
  ask)
    # 에이전트가 결정 질문을 v2 필드로 채워 올린다. 사용법:
    #   router.sh ask '<json>'  (title, task_id 필수. why/facts/options[{label,impact}]/recommended/recommended_reason/if_no_decision/deadline/link/session 선택)
    # request_id 가 없으면 task_id + 시각으로 만든다. dp 다중이면 dp 마다 한 번씩 부르면 된다.
    J="${1:?json required}"
    RID="$(printf '%s' "$J" | jq -r '.request_id // empty')"
    if [[ -z "$RID" ]]; then
      TID="$(printf '%s' "$J" | jq -r '.task_id // "ask"')"
      RID="${TID}-$(date +%s)"
      J="$(printf '%s' "$J" | jq -c --arg r "$RID" '. + {request_id:$r}')"
    fi
    _produce orchestration.decision_requests "$J"
    echo "$RID"
    ;;
  tail)
    topic="${1:?topic required}"; n="${2:-5}"
    timeout 15 rpk topic consume "$topic" --offset end -n "$n" --format json 2>/dev/null | jq -r '.value'
    ;;
  count)
    topic="${1:?topic required}"
    timeout 15 rpk topic consume "$topic" --offset start --format json 2>/dev/null | jq -s 'length'
    ;;
  chat-created|chat-dispatched|chat-closed|chat-abandoned)
    ev="${cmd#chat-}"
    python3 "$ROOT/scripts/chat_event.py" "${1:?task_id required}" "$ev" "${2:?chat_id required}"
    ;;
  record-dispatch)
    # 검증 게이트: 브리프 전달을 확인한 콘솔만 --verified 로 기록한다.
    python3 "$ROOT/scripts/record_dispatch.py" --verified "$@"
    ;;
  cron-task)
    # 크론 → 버스 글루: 예약 작업을 orchestration.tasks 에 발행한다.
    python3 "$ROOT/scripts/cron_task.py" "$@"
    ;;
  *)
    echo "unknown command: $cmd" >&2; exit 2;;
esac
