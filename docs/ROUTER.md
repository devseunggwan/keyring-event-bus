# 오케스트레이션 라우터 (Redpanda + Discord 결정 폼)

로컬 레드판다 한 노드가 이 머신에서 돌고, 그 위에서 작업 배분·결정 회수가 돈다.
결정 질문은 디스코드 `q-YYYY-MM-DD` 채널의 **스레드**로 올라가고, 스레드에 달린 답을 회수해 `orchestration.decisions` 로 넘긴다.

## 위치

| 무엇 | 경로 |
|---|---|
| 레드판다 실행 | `/opt/redpanda/bin/redpanda` (26.3.1, `linux.pkg.redpanda.com` .deb 직접 설치) |
| 레드판다 설정 | `~/workspace/orchestrator/conf/redpanda.yaml` |
| 레드판다 데이터 | `~/workspace/orchestrator/redpanda-data` (홈이라 VM 교체에도 남는다) |
| 전체 기동 | `~/workspace/orchestrator/bin/start-all.sh` |
| 레드판다만 | `~/workspace/orchestrator/bin/start-redpanda.sh` |
| 토픽 조작 | `~/workspace/orchestrator/bin/router.sh` |
| triage | `~/workspace/orchestrator/bin/triage.sh` |
| 디스코드 브리지 | `~/workspace/orchestrator/bin/discord_bridge.py` |
| 브리지 토큰 | `~/.config/keyring/discord_bot.env` (600, 인자·로그로 안 나감) |
| 브리지 상태 | `~/workspace/orchestrator/state/discord_bridge.json` |
| 로그 | `~/workspace/orchestrator/logs/` |

브로커 `127.0.0.1:9092` (admin 9644, schema registry 8081, pandaproxy 8082).

## 토픽

| 토픽 | 쓰는 것 |
|---|---|
| `orchestration.tasks` | 배분할 작업 `{task_id, title, goal, constraints, decision_points}` |
| `orchestration.triage` | triage 판정 `{task_id, lane, title, partition, offset}` |
| `orchestration.decision_requests` | 디스코드에 올릴 결정 질문 `{request_id, task_id, title, body, options[], recommended, link, session}` |
| `orchestration.decisions` | 결정 답 `{task_id, decision, note, question_no, thread_id, source}` |
| `orchestration.results` | 작업 결과 `{task_id, status, summary, checked, ts}` |

## 디스코드 결정 채널 (버튼 상호작용)

- 채널: **`q-keyring`** 하나만 쓴다(없으면 브리지가 만든다). 날짜별 `q-` 채널은 다른 시스템 것이므로 쓰지 않는다.
- 질문은 채널에 메시지 하나로 올라간다: 멘션 + `질문 #번호` + 굵은 제목 + 본문 + 선택지 목록 + 추천 + 참고 링크 + 묻는 세션.
- 선택지마다 버튼이 붙고, 마지막에 **직접 입력** 버튼이 있다(누르면 모달).
- 답을 받으면 `orchestration.decisions` 에 넣고, 메시지를 `✅ 답: …` 로 바꾼 뒤 90초 후 지운다.
- 버튼 상호작용은 게이트웨이(WebSocket)로만 받을 수 있다. 이 환경은 프록시(`HTTPS_PROXY`) 경유로 `wss://gateway.discord.gg` 에 붙는다. `websockets` 패키지를 `pip --user --break-system-packages` 로 설치했다.
- 인텐트는 0 (interactions 전용). INTERACTION_CREATE 만 받는다.

## 배분 (triage → 작업)

| 레인 | 하는 일 |
|---|---|
| `decision` | `orchestration.decision_requests` 로 → 디스코드 버튼 질문 |
| `external` | 사용자 승인 질문을 먼저 올린다. 승인 전에는 아무것도 실행하지 않는다 |
| `research`/`build`/`ops` | `state/dispatch.queue.jsonl` 에 적는다 → 훅이 작업 전용 사이드 채팅을 만들고 일을 넘긴다 |

- `bin/triage.sh`: tasks → triage 레인 판정
- `bin/dispatcher.py`: triage → 위 셋 중 하나로
- 훅 `orchestrator_dispatch_watch`(10초): 대기열에 새 항목이 있으면 깨어나 사이드 채팅 생성·배분

## 라우팅 규칙 (사용자가 정한 것)

0. **불변 규칙: 콘솔은 들어온 모든 요청을 무조건 사이드 채팅으로 배분한다. 콘솔이 직접 처리하면 규칙 위반이다. 시스템 수정·설정 변경 요청도 예외 없이 배분한다.** 이 규칙은 콘솔 인수인계(컨텍스트 교체) 때도 이어진다. 근거: `state/context_budget_plan.md`, 스냅샷 `state/console_handoff.md` 최상단.
1. 새 작업은 `orchestration.tasks` 에 넣는다.
2. triage 가 레인을 판정한다: `research` / `build` / `ops` / `decision` / `external`.
3. `decision` 은 디스코드 버튼 질문으로 묻는다. `external` 은 사용자 승인 뒤에만 진행한다.
4. `research`/`build`/`ops` 는 작업 전용 사이드 채팅을 만들어 넘기고, **끝나면 그 채팅은 삭제**한다.
5. 사용자가 정하지 않은 선택을 대신 정하지 않는다.

## VM 교체 후 복구

- **살아남는 것**: `redpanda-data`, 설정, 토픽, 코드, 토큰 파일, `~/.local` 의 websockets
- **죽는 것**: 레드판다 프로세스, 디스코드 브리지 프로세스
- **복구**: `~/workspace/orchestrator/bin/start-all.sh` 한 줄. 예약 작업 `orchestrator-autorecover` 가 10분마다 확인한다

## 함정 (겪은 것)

- 이 VM 은 `apt update` 가 프록시 403 으로 막혀 있다. 패키지는 `.deb` 를 직접 받아 `dpkg -i`.
- `getent hosts`·`socket.gethostbyname` 은 프록시 환경에서 실패한다. curl 과 websockets 의 proxy 옵션은 정상.
- `rpk topic consume --offset start` 는 끝나지 않는다. `-n` 또는 `timeout` 을 붙인다.
- `rpk` 는 pretty JSON 을 낸다. `| jq -c '.'` 로 한 줄씩 만들어야 한다.
- `rpk topic describe --format json` 의 파티션 필드는 `partition` 이다(`id` 아님).
- `set -euo pipefail` 에서 `[[ ... ]] && continue` 는 루프 마지막에서 exit 1 이 되어 스크립트를 죽인다. `if ...; then continue; fi` 로 쓴다.
- 토큰을 `env VAR=... python3` 형태로 넘기면 `/proc/<pid>/cmdline` 에 노출된다. 파일(600)에서 읽어 환경변수로 넘긴다.
- triage 키워드 판정은 부정문에 약하다("결정이 필요한 지점은 없다" → decision). 키워드를 좁혀 두었다.

## 남은 한계

- 진짜 푸시가 아니다. 요청 폴링 10초, 결정 감시 10초.
- 게이트웨이가 끊기면 최대 60초 백오프로 재접속한다. 그 사이 버튼 클릭은 3초 안에 응답하지 못해 "상호작용 실패"가 뜰 수 있다.

## 배분의 실제 구조 (2026-12-05 실측으로 바꿈)

- 훅 작업자에게는 `chat_create` / `chat_send_message` 도구가 없다. 그래서 훅은 "배분 대기: <task_id> (<lane>)" 한 줄만 이 대화에 남기고, **사이드 채팅 생성과 작업 전달은 이 대화의 키링이 직접** 한다.
- 작업 채팅에는 결과를 `orchestration.results` 에 produce 하는 명령과, **결정이 필요하면 `bin/router.sh publish-request '<json>'` 로 `orchestration.decision_requests` 에 넣어 디스코드 스레드로 묻고, 임의로 정하지 말라**는 것을 함께 적는다. (결정을 채팅에서 직접 묻지 않는다 — 채팅에서 물으면 디스코드로 안 가고 놓친다.)
- 작업이 끝나면 그 채팅은 지운다(사용자 지시).

## 역할 분담 (2026-12-05 사용자 지시)
- **고정 콘솔 채팅** `fcef37cf-8f8e-4e88-94a4-775c702ce141` 「오케스트레이터 콘솔 (고정)」이 라우터다. 요청을 받아 triage·배분·결정 회수를 맡고, 작업은 다른 사이드 채팅에 위임하고 끝나면 지운다.
- 다른 채팅(특히 이 대화)은 오케스트레이터 노릇을 하지 않는다. 훅 delivery 도 콘솔로 보낸다.
- 디스코드 `q-keyring` 채널에 사용자가 쓴 일반 메시지가 요청 입구다(브리지가 tasks 토픽으로 올린다).

## 메모리·성능 (2026-12-05 점검)
- 요청 폴링은 **파티션별 오프셋 포인터**(`state/discord_bridge.json` 의 `req_offsets`)로 새 레코드만 읽는다. 예전엔 10초마다 `--offset start` 로 토픽 전체를 다시 읽어 15초짜리 서브프로세스가 겹쳐 돌았다.
- `rpk` 는 pretty JSON 을 **여러 줄로** 낸다. 한 줄씩 `json.loads` 하면 전부 버려진다. `json.JSONDecoder.raw_decode` 로 연속 객체를 읽는다(`_decode_stream`).
- rpk 호출은 `asyncio.to_thread` 로 넘겨 게이트웨이 이벤트 루프를 막지 않는다.
- 상태 파일 쓰기는 `STATE_LOCK`(RLock)으로 직렬화한다.
- 브리지 로그는 5MB 넘으면 `.1` 로 한 번 밀고 새로 쓴다.
- 게시 실패 시 오프셋을 올리지 않고 다음 폴에서 재시도한다.

## 인계 (2026-12-05 20:56)
- 이 대화(「미니앱으로 결정 질문과 선택지 받기」, chat_id 271ed1a1-…)는 오케스트레이션에서 손을 뗐다. 이후 라우터는 「오케스트레이터 콘솔 (고정)」(`fcef37cf-8f8e-4e88-94a4-775c702ce141`).
- 인계 시점 상태: 레드판다·브리지 실행 중, 훅 2개 enabled(delivery=콘솔), 자동복구 크론 10분, 토픽 5개 정상.

## 결과 회신 + 확인 버튼 (2026-12-05 추가)
- `orchestration.results` 를 브리지가 `result_offsets` 포인터로 따라간다. `task_id` 가 `req-*`(디스코드 요청)면 `requests` 매핑에 저장한 **원 요청 메시지에 답장**으로 결과를 붙인다.
- 결과 메시지에는 **확인** 버튼(`custom_id = res:<task_id>:<partition>:<offset>`)이 달린다. 누르면 그 결과 메시지를 지운다(승관님 지시: "결과 확인되면 디스코드로 전달, 확인 버튼 누르면 정리"). 실전 검증: `result ack delete … -> 204`.
- `requests` 매핑은 on_message/_ingest 가 `task_id -> {channel_id, message_id}` 로 저장(최근 500개).

## 놓친 메시지 REST 스윕 (2026-12-05 추가)
- 게이트웨이 MESSAGE_CREATE 를 놓칠 수 있어, 10초 폴마다 `sweep_channel` 이 `GET /channels/{ch}/messages?limit=20` 으로 최근 메시지를 다시 훑어 `seen_messages` 에 없는 승관님 메시지를 `_ingest` 로 줍는다. 게이트웨이 본문이 비어 와도 REST 응답에는 본문이 실려 온다.
- `_ingest` 로 입구 로직을 통일했다(게이트웨이·스윕 공용). 중복은 `seen_messages` 로 막는다.

## 절대 규칙: 콘솔은 무조건 배분한다 (2026-12-05 승관님 지시)
- 콘솔 채팅은 **어떤 요청이든 반드시 작업 전용 사이드 채팅에 배분**한다. 콘솔이 직접 처리하면 규칙 위반이다.
- 시스템 수정·설정 변경·오케스트레이터 개선 요청도 예외 없이 배분한다. (단, 배선 자체를 고치는 구현은 작업 채팅이 제안·문서화하고 콘솔이 적용 확인하는 흐름으로 한다.)
- 이 규칙은 **콘솔 인수인계(컨텍스트 교체) 때도 반드시 이어진다.** 핸드오프 노트 최상단과 새 콘솔의 첫 지시에 이 규칙을 넣는다.
- 흐름: 요청 수신 → chat_create(작업 채팅) → chat_send_message(위임) → 결과 회수(results) → 디스코드 답장 → chat_delete.
