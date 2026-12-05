#!/usr/bin/env bash
# 콘솔(라우터) 인수인계용 스냅샷을 만든다.
# 새 콘솔 채팅이 "지금 상태"를 한 파일에서 읽고 이어받도록, 대화 원문이 아니라 상태만 뽑는다.
#
# 사용법:
#   console_snapshot.sh                 # ~/workspace/orchestrator/state/console_handoff.md 로 쓴다
#   console_snapshot.sh --print         # 화면에만 출력
#
# 넘기는 것: 진행 중/대기 작업, 최근 결과, 열린 결정 질문, 훅·크론·프로세스 상태, 경로 안내.
# 넘기지 않는 것: 지나간 대화 원문(스냅샷에는 절대 담지 않는다).
set -euo pipefail
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
ROOT="$HOME/workspace/orchestrator"
STATE="$ROOT/state"
OUT="$STATE/console_handoff.md"
PRINT_ONLY=0
[[ "${1:-}" == "--print" ]] && PRINT_ONLY=1

# 인수인계 임계 사용률 — 승관님 확정값(2026-12-05 21:37, ctx-budget-1, discord #100011).
# 콘솔은 이 값(70%)을 넘기면 새 콘솔로 인수인계한다. session_status 의 context_used_percent 와 비교.
HANDOFF_PCT=70
WARN_PCT=55
HARD_PCT=85

now="$(date '+%Y-%m-%d %H:%M:%S %Z')"

# --- 대기열(아직 배분 안 된 작업) ---
QUEUE="$STATE/dispatch.queue.jsonl"
DISPATCHED="$STATE/dispatched.jsonl"
pending="$(jq -rs --slurpfile d "$DISPATCHED" '
  [ .[] as $q
    | select( ([ $d[0][]? | .task_id ] | index($q.task_id)) | not )
    | $q ] | sort_by(.queued_at) ' "$QUEUE" 2>/dev/null || echo '[]')"
[[ -z "$pending" || "$pending" == "null" ]] && pending='[]'

# --- 최근 배분(사이드 채팅에 넘긴 작업) ---
recent_dispatched="$(tail -n 20 "$DISPATCHED" 2>/dev/null | jq -rs '.' || echo '[]')"
[[ -z "$recent_dispatched" || "$recent_dispatched" == "null" ]] && recent_dispatched='[]'

# --- 최근 결과(results 토픽 최근 10) ---
# consume_all.sh 는 high_watermark 만큼만 읽고 즉시 끝난다(tail 은 -o end 로 매달릴 수 있다).
recent_results="$("$ROOT/bin/consume_all.sh" orchestration.results 2>/dev/null \
  | jq -rs 'map(.value | (try fromjson catch .)) | .[-10:]' 2>/dev/null || echo '[]')"
[[ -z "$recent_results" || "$recent_results" == "null" ]] && recent_results='[]'

# --- 열린 결정 질문(브리지 상태의 questions 중 미답) ---
open_questions="$(jq -c '[.questions[]? | select(.answered != true)]' "$STATE/discord_bridge.json" 2>/dev/null || echo '[]')"
[[ -z "$open_questions" || "$open_questions" == "null" ]] && open_questions='[]'

# --- 인프라 상태 ---
if timeout 5 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; then rp="healthy"; else rp="DOWN"; fi
if pgrep -f "python3 $ROOT/bin/discord_bridge.py" >/dev/null; then br="running"; else br="DOWN"; fi
topics="$(timeout 10 rpk topic list 2>/dev/null | awk 'NR>1{print $1}' | paste -sd, - || echo '?')"

cat > "${OUT}.tmp" <<EOF
# 콘솔 인수인계 노트

## ⚠️ 최상단 규칙 (인수인계 때도 그대로 이어진다)
- **콘솔은 들어온 모든 요청을 무조건 사이드 채팅으로 배분한다. 콘솔이 직접 처리하면 규칙 위반이다.**
- 시스템 수정·설정 변경 요청도 예외 없이 사이드 채팅에 배분한다. 콘솔은 라우팅·배분·결정 회수만 한다.
- 이 규칙은 컨텍스트 교체(새 콘솔 인수인계) 뒤에도 동일하게 유지된다. 새 콘솔은 이 노트를 읽는 즉시 이 규칙을 따른다.
- 규칙 원문·전체 운영 방식: \`~/workspace/orchestrator/ROUTER.md\`

- 생성: $now
- 생성 도구: \`bin/console_snapshot.sh\` (상태 파일에서 자동 추출. 대화 원문 없음)
- 역할: 이 노트를 읽는 새 콘솔 채팅이 「오케스트레이터 콘솔 (고정)」의 라우터 역할을 이어받는다.
- 컨텍스트 예산: 경고 ${WARN_PCT}% / **인수인계 ${HANDOFF_PCT}% (확정, 권고·확인 가능)** / 비상 ${HARD_PCT}% (확정, 확인 없이 강행+알림). 현재 사용률은 \`session_status\` 의 context_used_percent 로 재서 ${HANDOFF_PCT}% 넘으면 인수인계, ${HARD_PCT}% 넘으면 확인 없이 강행한다.

## 인프라 상태
- Redpanda: $rp (127.0.0.1:9092)
- Discord 브리지: $br
- 토픽: $topics
- 전체 기동: \`~/workspace/orchestrator/bin/start-all.sh\`

## 아직 배분 안 된 작업 (dispatch.queue 에 있고 dispatched 에 없음)
\`\`\`json
$pending
\`\`\`

## 최근 배분 (사이드 채팅에 넘긴 작업, 최근 20)
\`\`\`json
$recent_dispatched
\`\`\`

## 최근 결과 (orchestration.results 최근 10)
\`\`\`json
$recent_results
\`\`\`

## 열린 결정 질문 (디스코드에서 아직 답 안 온 것)
\`\`\`json
$open_questions
\`\`\`

## 이어받는 절차 (새 콘솔이 할 일)
0. **최상단 규칙을 먼저 따른다: 모든 요청은 사이드 채팅으로 배분, 직접 처리 금지(시스템 수정·설정 변경 포함).**
1. 위 「아직 배분 안 된 작업」을 읽고, 각 항목을 사이드 채팅으로 배분한다(아래 규칙).
2. 「열린 결정 질문」은 디스코드 \`q-keyring\` 답을 기다린다. 훅이 답을 이 콘솔로 가져온다.
3. 훅 2개(\`orchestrator_dispatch_watch\`, \`redpanda_decision_watch\`)의 delivery 가 이 새 콘솔 chat_id 를 가리키는지 확인한다.
4. 결과는 \`bin/router.sh publish-result\` 로 남기고, 디스코드 요청(req-*)이면 브리지가 원 요청에 답장으로 붙인다.

## 참고 경로
- 라우터 문서: \`~/workspace/orchestrator/ROUTER.md\`
- 컨텍스트 예산 설계: \`~/workspace/orchestrator/state/context_budget_plan.md\`
- 상태 디렉터리: \`~/workspace/orchestrator/state/\`
- 훅 스크립트: \`~/hooks/scripts/orchestrator_dispatch_watch.sh\`, \`~/hooks/scripts/redpanda_decision_watch.sh\`
EOF

if [[ "$PRINT_ONLY" -eq 1 ]]; then
  cat "${OUT}.tmp"
  rm -f "${OUT}.tmp"
else
  mv "${OUT}.tmp" "$OUT"
  echo "wrote $OUT"
fi
