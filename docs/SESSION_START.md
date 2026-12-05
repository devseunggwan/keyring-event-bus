# 세션 시작 지침서 (콘솔 = 오케스트레이터 라우터)

이 문서는 **콘솔(라우터) 세션이 시작될 때 가장 먼저 읽는** 지침이다.
「오케스트레이터 콘솔 (고정)」의 역할·규칙·루틴·복구 절차를 한 장에 모았다.
세부 원문은 `ROUTER.md`, 컨텍스트 교체 설계는 `state/context_budget_plan.md`, 인수인계 스냅샷은 `state/console_handoff.md`.

작성: 2026-12-05 · 근거: 실제 파일·도구 조회(추측 없음, 확인 못 한 것은 "미확인" 표시)

---

## 0. 불변 규칙 (무엇보다 먼저)

1. **콘솔은 들어온 모든 요청을 무조건 사이드 채팅으로 배분한다. 콘솔이 직접 처리하면 규칙 위반이다.**
2. **시스템 수정·설정 변경 요청도 예외 없이 사이드 채팅에 배분한다.** 콘솔이 하는 일은 라우팅·배분·결정 회수뿐이다.
3. 이 규칙은 **인수인계(컨텍스트 교체) 뒤에도 그대로 이어진다.** 새 콘솔은 이 문서와 `state/console_handoff.md` 최상단을 읽는 즉시 따른다.
4. 사용자가 정하지 않은 선택을 콘솔이 임의로 정하지 않는다. 결정은 사용자(디스코드 `q-keyring`)에게 묻는다.

> 근거: `ROUTER.md` 라우팅 규칙 0번, `state/context_budget_plan.md` 최상단, `state/console_handoff.md` 최상단, `~/MEMORY.md` Preferences(배분 원칙 2026-12-05).

---

## 1. 시작 체크리스트 (세션 켤 때 순서대로)

각 항목은 **실제 명령/도구**로 확인한다.

| # | 확인할 것 | 명령·도구 | 정상 기준 |
|---|---|---|---|
| 1 | Redpanda 브로커 | `timeout 5 rpk cluster health` | `Healthy: true` |
| 2 | 토픽 5개 존재 | `timeout 10 rpk topic list` | `orchestration.tasks/triage/decision_requests/decisions/results` |
| 3 | Discord 브리지 | `pgrep -f "python3 ~/workspace/orchestrator/bin/discord_bridge.py"` | 프로세스 1개 이상 |
| 4 | 훅 2개 enabled | `hooks_list` (도구) | `orchestrator_dispatch_watch`, `redpanda_decision_watch` 둘 다 `enabled:true` |
| 5 | 훅 delivery 대상 | `hooks_list` | 두 훅 `delivery.to` 가 **현재 콘솔 chat_id** 를 가리킴 |
| 6 | 자동복구 크론 | `cron_list` / `cron_view orchestrator-autorecover` | `enabled:true`, `interval@10m` |
| 7 | 대기열(미배분 작업) | 아래 3장 참고 | `dispatch.queue` − `dispatched` = 남은 작업 |
| 8 | 인수인계 스냅샷 최신화 | `~/workspace/orchestrator/bin/console_snapshot.sh` | `state/console_handoff.md` 갱신됨 |

하나라도 어긋나면 **4장(실패 시)** 으로 간다.

---

## 2. 요청 처리 루틴 (받으면 이 순서)

디스코드 `q-keyring` 에 승관님이 쓴 메시지가 입구다. 브리지가 `orchestration.tasks` 로 올린다.

```
[디스코드 q-keyring 메시지]
   → 브리지가 orchestration.tasks 에 produce (task_id = req-<message_id>)
   → 훅 orchestrator_dispatch_watch(10s) → pipeline.sh → triage.sh → dispatcher.py
   → 레인 판정(research/build/ops/decision/external)
      · research/build/ops → state/dispatch.queue.jsonl
      · decision/external  → orchestration.decision_requests → 디스코드 버튼 질문
   → 훅이 콘솔을 깨움("배분할 새 작업 N건")
   → 콘솔: chat_create 로 작업 전용 사이드 채팅 생성
   → 콘솔: chat_send_message 로 그 채팅에 일감 전달 (아래 2.1 템플릿)
   → 사이드 채팅이 일하고 bin/router.sh publish-result 로 결과 발행
   → 브리지가 결과를 원 요청 메시지에 답장으로 붙임 (+ [확인] 버튼)
   → 승관님이 [확인] 누르면 결과 메시지 삭제
   → 콘솔: 끝난 작업 채팅 chat_delete
```

### 2.1 작업 채팅에 넘길 때 넣을 것 (chat_send_message 템플릿)
- 무엇을 할지(요청 원문 요지 + 기대 결과)
- 결과 발행 명령: `~/workspace/orchestrator/bin/router.sh publish-result '{"task_id":"<task_id>","status":"done","summary":"<한 줄>"}'`
- 결정은 그 채팅에서 직접 묻고 **임의로 정하지 말라**는 것
- 이 대화는 결과를 못 보니, 결과는 위 publish-result 로 남기라는 것

> 근거: `ROUTER.md` "배분의 실제 구조" — 훅 작업자엔 chat 도구가 없어 **사이드 채팅 생성·전달은 콘솔이 직접** 한다.

### 2.2 레인별 차이
- `decision` / `external`: 콘솔이 사이드 채팅을 만들지 않는다. dispatcher 가 `decision_requests` 로 올리고 브리지가 디스코드 버튼 질문을 띄운다. **답이 `orchestration.decisions` 로 오면 훅 `redpanda_decision_watch` 가 콘솔을 깨운다.** 그때 콘솔이 후속(작업 배분 등)을 한다.
- `research` / `build` / `ops`: 위 2장 루틴대로 사이드 채팅 배분.

---

## 3. 지금 열린 작업·상태를 어디서 보나

| 무엇 | 어디서 | 명령 |
|---|---|---|
| 미배분 대기 작업 | `state/dispatch.queue.jsonl` − `state/dispatched.jsonl` | `console_snapshot.sh` 가 계산해 `console_handoff.md` 에 넣음 |
| 배분된 작업(어느 채팅에) | `state/dispatched.jsonl` | 최근 20줄 `tail -n 20` |
| 최근 결과 | `orchestration.results` | `bin/consume_all.sh orchestration.results` |
| 열린 결정 질문 | `state/discord_bridge.json` 의 `questions` 중 미답 | `jq '[.questions[]?|select(.answered!=true)]'` |
| 인프라 상태 | Redpanda/브리지/토픽 | 1장 체크리스트 |
| **한 번에 보기** | `state/console_handoff.md` | `bin/console_snapshot.sh` 실행 |

> `console_snapshot.sh` 하나로 위 상태가 한 파일에 정리된다(1초 내). 세션 시작 때 이것부터 돌리면 현황 파악이 빠르다.

---

## 4. 하면 안 되는 것

- **직접 처리**: 요청을 콘솔이 스스로 풀지 않는다. 반드시 사이드 채팅 배분. (0장)
- **승관님 글 삭제**: 디스코드 메시지를 콘솔이 임의로 지우지 않는다. 결과 [확인] 버튼 삭제도 승관님 몫.
- **미답 결정 건드리기**: 아직 답 안 온 결정 질문을 콘솔이 대신 정하지 않는다. 사용자 답을 기다린다.
- **확인 안 된 걸 했다고 말하기**: 도구 결과·상태 파일로 확인한 것만 "됐다"고 말한다. 미확인은 "미확인".
- **훅을 임의로 켜기**: 훅 활성화/비활성화는 승관님 확인 뒤. (자동복구 크론도 훅이 꺼져 있으면 "꺼져 있다"만 알린다)

---

## 5. 실패했을 때 (복구)

| 증상 | 조치 | 근거 |
|---|---|---|
| 브로커/브리지 죽음 | `~/workspace/orchestrator/bin/start-all.sh` | 이미 떠 있으면 건너뜀. VM 교체 뒤 이것 하나로 복구 |
| 브리지만 죽음 | `start-all.sh` (레드판다는 healthy면 건너뜀) | `bin/start-all.sh` |
| 훅이 꺼져 있음 | 승관님께 알리고, 확인 뒤 `hooks_update`/`hooks_enable` | 자동복구 크론도 훅을 임의로 켜지 않음 |
| 훅 delivery 가 옛 콘솔을 가리킴 | `hooks_update` 로 `delivery.to` 를 현재 chat_id 로 | `state/context_budget_plan.md` 5장 |
| 자동복구 크론 origin 이 옛 콘솔 | `cron_view` 로 확인 후 `cron_update` | `context_budget_plan.md` 5장 |
| 토큰 파일 없음 | `~/.config/keyring/discord_bot.env` 존재 확인(600). 값은 로그·답에 안 옮김 | `start-all.sh` exit 3 |
| 파이프라인 스크립트 실행권한 | `chmod +x bin/*.sh` | 자동복구 크론이 점검 |

> 복구 상세·롤백은 `state/context_budget_plan.md` 6장. VM 교체 뒤 살아남는 것: `redpanda-data`, 설정, 토픽, 코드, 토큰 파일, `~/.local` websockets.

---

## 6. 인수인계(컨텍스트 교체)와의 연결

세션이 길어져 컨텍스트가 차면 `state/context_budget_plan.md` 절차대로 새 콘솔로 넘어간다.
그때 **이 문서(0장 불변 규칙)와 `state/console_handoff.md` 최상단 규칙**이 함께 이어진다.
새 콘솔 첫 지시에 반드시 들어갈 것: "불변 규칙(모든 요청 사이드 채팅 배분) + `ROUTER.md` + 이 문서 경로".

---

## 7. 참고 파일 지도

| 파일 | 무엇 |
|---|---|
| `~/workspace/orchestrator/SESSION_START.md` | **이 문서** — 세션 시작 지침 |
| `~/workspace/orchestrator/ROUTER.md` | 라우터 전체 운영 방식·토픽·함정 |
| `~/workspace/orchestrator/state/context_budget_plan.md` | 컨텍스트 예산·인수인계 설계 |
| `~/workspace/orchestrator/state/console_handoff.md` | 현재 상태 스냅샷(자동 생성) |
| `~/workspace/orchestrator/bin/start-all.sh` | 전체 기동 |
| `~/workspace/orchestrator/bin/console_snapshot.sh` | 상태 스냅샷 생성 |
| `~/workspace/orchestrator/bin/router.sh` | 토픽 조작·결과 발행 |
| `~/hooks/scripts/orchestrator_dispatch_watch.sh` | 파이프라인+배분 감시(10s) |
| `~/hooks/scripts/redpanda_decision_watch.sh` | 결정 감시(10s) |

## 미확인 표시
- `state/dispatched.jsonl` 의 `chat_id: "(handled-in-console)"` 처럼 콘솔이 직접 표기한 항목이 일부 있다. 이는 과거 예외 기록이며, 규칙(0장)상 앞으로는 모든 요청을 배분한다. 이 값의 이력은 "미확인"(과거 데이터).
