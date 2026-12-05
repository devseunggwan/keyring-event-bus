# keyring-event-bus

이벤트 버스(로컬 Redpanda) 기반 오케스트레이션 하네스입니다. 작업 배분·triage·결정 회수를 한 머신에서 돌리고, 결정이 필요한 질문은 Discord 버튼으로 주고받습니다.

## 구성

| 토픽 | 쓰는 것 |
|---|---|
| `orchestration.tasks` | 배분할 작업 `{task_id, title, goal, constraints, decision_points}` |
| `orchestration.triage` | triage 판정 `{task_id, lane, ...}` |
| `orchestration.decision_requests` | Discord에 올릴 결정 질문 |
| `orchestration.decisions` | 결정 답 |
| `orchestration.results` | 작업 결과 `{task_id, status, summary, checked, ts}` |

### 스크립트

- `bin/start-all.sh` — Redpanda + Discord 브리지 전체 기동 (재시작 뒤 복구 진입점)
- `bin/start-redpanda.sh` — Redpanda만
- `bin/triage.sh` · `bin/dispatcher.py` · `bin/pipeline.sh` — 작업 판정·배분
- `bin/discord_bridge.py` — Discord 버튼 질문 / 답 회수 / 결과 회신
- `bin/router.sh` · `bin/consume_all.sh` — 토픽 조회·소비
- `conf/redpanda.yaml` — Redpanda 설정 (`${HOME}` 기준)

## 설정

1. Redpanda 설치 후 `conf/redpanda.yaml` 의 `data_directory` / `coredump_dir` 경로를 환경에 맞춘다.
2. `.env.example` 을 `~/.config/keyring/discord_bot.env` 로 복사해 봇 토큰·길드·사용자 ID를 채우고 `chmod 600`.
3. `bin/start-all.sh` 실행.

## 보안

- 봇 토큰은 **파일에서만** 읽어 환경변수로 넘긴다. 저장소·로그·인자에 값을 남기지 않는다.
- `state/`, `logs/`, `redpanda-data/`, `lib/` 는 런타임 산출물이며 `.gitignore` 로 제외한다.

## 라이선스

MIT (승관님이 다르게 정하면 바꾼다)
