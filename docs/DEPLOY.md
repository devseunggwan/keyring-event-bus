# 배포 (Deploy)

## 원칙: 레포가 정본

`devseunggwan/keyring-event-bus` 의 **main 머지가 곧 정본**이다. 로컬 운영 트리
(기본 `~/workspace/orchestrator`)는 그 정본의 **배포본**이다.

- 코드는 **레포에서 고치고 → PR → main 머지 → 로컬로 배포**한다.
- 로컬에서 먼저 고쳐 레포로 옮기던 방식은 폐기했다(2026-12-06 운영자 확정, 디스코드 #100046).
- 배포는 `scripts/deploy.sh` 하나로 한다. 손으로 파일을 복사하지 않는다.

## 한 줄 요약

```bash
scripts/deploy.sh            # origin/main 을 로컬 운영 트리로 배포(재기동+헬스체크+실패시 롤백)
scripts/deploy.sh --check    # 무엇을 배포할지·현재 SHA·보호 대상만 확인(쓰기 없음)
scripts/deploy.sh --rollback # 직전 스냅샷으로 되돌리고 재기동
scripts/deploy.sh --ref <sha|tag>   # 특정 커밋/태그 배포(롤백 대상 지정 배포에 유용)
```

환경변수로 경로를 바꿀 수 있다: `KEYRING_DEPLOY_REPO`, `KEYRING_DEPLOY_TARGET`.

## 배포가 하는 일

1. **프리플라이트** — 레포·git·rsync·python3·jq 존재, 운영 트리 존재 확인.
2. **의존성/경로 확인** — `rpk`(없으면 ensure-redpanda 가 연결), 디스코드 토큰 파일,
   start 스크립트 존재.
3. **스냅샷** — 지금 운영 코드 디렉터리(`scripts bin conf docs skills hooks` + 최상위
   문서)를 `state/deploy/snapshots/<타임스탬프>/` 에 복사. **롤백의 근거**다.
4. **동기화** — `git archive <ref>` 로 ref 트리를 임시로 풀어 운영 트리로 `rsync`.
   - 작업트리 HEAD 를 움직이지 않는다(다른 채팅이 같은 체크아웃을 써도 안전).
   - `--delete` 를 쓰지 않는다: 운영 트리의 비레포 파일(`ROUTER.md` 등)과 런타임
     디렉터리를 지우지 않는다.
   - **보호 대상은 절대 덮어쓰지 않는다**: `state/ logs/ redpanda-data/
     redpanda-coredump/ vendor/ notes/ .git .env`, 그리고 `*.pid *.log __pycache__`.
5. **bin/scripts 호환** — 레포는 `scripts/` 를 쓴다. 라이브 훅·systemd 가 부르는
   `bin/` 은 `scripts/` 심링크로 맞춘다(레거시 `bin/` 디렉터리는 스냅샷에 보관 후 교체).
6. **재기동** — `scripts/start-all.sh` (= ensure-redpanda → start-redpanda(systemd) →
   start-bridge(systemd)). **배포 커밋이 바뀌었으면 장수 프로세스(브리지·레드판다)를
   먼저 내려 새 코드로 다시 띄운다** — 파일만 갱신하고 프로세스가 옛 코드를 메모리에
   들고 있으면 동작이 안 바뀌는 함정을 막는다. 같은 커밋이면 멱등하게 건너뛴다.
7. **헬스체크** — 브로커 healthy · 브리지 alive · 훅 enabled 로드/폴 갱신.
8. **실패 시 자동 롤백** — 스냅샷 복원 → 재기동 → 헬스체크. 롤백도 실패하면 수동 복구.

**멱등**: 같은 ref 면 파일이 그대로이고, 재기동은 이미 떠 있으면 건너뛴다. 여러 번 돌려도 안전하다.
**단, 코드가 바뀐 배포는 반드시 재기동한다** — `state/deploy/current_sha` 와 배포 커밋이 다르면
브리지·레드판다를 내렸다 다시 띄운다(옛 코드 방지). 이게 없으면 파일은 최신인데 동작은
옛 버전인 상태가 된다.

## 상태 파일은 왜 안전한가

`state/`, `logs/`, `redpanda-data/`, `vendor/` 는 레포 `.gitignore` 대상이라
`git archive` 산출물에 없다. 게다가 deploy.sh 가 명시적으로 제외하고 보호 목록에 둔다.
동기화는 `--delete` 를 쓰지 않으므로 이 디렉터리에는 아무 일도 일어나지 않는다.

## 롤백

### 자동 롤백
배포 7단계(헬스체크)가 실패하면 deploy.sh 가 **직전 스냅샷**으로 되돌리고 재기동한다.
"배포 실패, 롤백으로 이전 상태 복구함" 이 나오면 정상적으로 되돌아간 것이다.

### 수동 롤백
```bash
scripts/deploy.sh --rollback                 # 가장 최근 스냅샷으로
ls state/deploy/snapshots/                    # 스냅샷 목록
# 특정 스냅샷으로: 스냅샷을 직접 골라 복원
TARGET=~/workspace/orchestrator
SNAP=state/deploy/snapshots/<타임스탬프>
for d in scripts bin conf docs skills hooks; do
  [ -e "$SNAP/$d" ] && { rm -rf "$TARGET/$d"; rsync -a "$SNAP/$d" "$TARGET/"; }
done
scripts/start-all.sh
```

### 특정 커밋으로 되돌리기(스냅샷이 없거나 git 이력 기준으로 갈 때)
```bash
scripts/deploy.sh --ref <이전_정상_sha_or_tag>
```
배포 전에 태그를 찍어 두면 편하다: `git tag deploy-$(date +%Y%m%d_%H%M)`.

## 수동 복구 (자동·롤백 모두 실패했을 때)

1. **브로커가 안 뜸** — `bash scripts/ensure-redpanda.sh` 로 바이너리 재연결 후
   `bash scripts/start-redpanda.sh`. `/opt` 는 VM 교체마다 리셋되므로 이 단계가 필요하다.
   로그: `logs/redpanda.log`.
2. **브리지가 안 뜸** — 토큰 파일 `~/.config/keyring/discord_bot.env` 확인 후
   `bash scripts/start-bridge.sh`. 로그: `logs/discord_bridge.log`.
   `discord.com` 은 aiohttp 로 DNS 가 안 풀릴 수 있다(egress 프록시 필요) — start-bridge 가
   `~/.config/keyring/orchestrator_proxy.env`(600)로 프록시를 넘긴다.
3. **훅이 안 돎** — 훅 정의는 `~/hooks/definitions/*.json`, 폴 스케줄은
   `~/hooks/runtime/poll-schedule/`. 정의의 `enabled:true` 와 스크립트 경로를 확인한다.
4. **레드판다 프로세스가 죽었는데 pidfile 이 남음** — start-redpanda 가 stale pidfile 을
   `/proc/<pid>/cmdline` 으로 검증하고 지운다. 수동이면 `rm -f state/redpanda.pid`.
5. **유닛이 사라짐(VM 교체)** — `start-all.sh` 가 `systemd-run` 으로 다시 세운다.
   이 VM 은 온디멘드라 `~/` 만 영속이다(`/opt`·`/usr/local/bin`·systemd 유닛·`/tmp` 는 소멸).

## VM 교체 후 복구 (온디멘드 전제)

**이 VM 은 영속 인스턴스가 아니다.** `~/`(홈)만 영속이고 나머지 —
`/opt`, `/usr/local/bin`, systemd 유닛(`/run/systemd/transient/*`), `/tmp` — 는
교체마다 **소멸**한다. 운영 설계는 이 전제 위에 선다: 홈에 정본을 두고, 시스템 경로는
**매번 홈에서 재구성**한다.

### 홈 vs 시스템 경로 (무엇이 남고 무엇이 사라지나)

| 위치 | 영속? | 무엇 | 복구 방법 |
|---|---|---|---|
| `~/workspace/orchestrator/` (코드·state·logs·vendor·redpanda-data·conf) | ✅ 남음 | 정본 소스, 상태, 레드판다 데이터, 벤더 바이너리 | 그대로 |
| `~/workspace/orchestrator/vendor/redpanda-root/` | ✅ 남음 | 레드판다·rpk 바이너리 트리 | 심링크만 다시 걸면 됨 |
| `~/.config/keyring/*.env` | ✅ 남음 | 봇 토큰·프록시(600) | 그대로 |
| `~/hooks/` (definitions·runtime·state) | ✅ 남음 | 훅 정의·폴 스케줄·상태 | 런타임이 재개 |
| `/opt/redpanda` | ❌ 소멸 | 홈 트리로의 **심링크** | `ensure-redpanda.sh` 가 재생성 |
| `/usr/local/bin/rpk` | ❌ 소멸 | `/opt/redpanda/bin/rpk` 로의 **심링크** | `ensure-redpanda.sh` 가 재생성 |
| `praxis-redpanda` / `praxis-discord-bridge` 유닛 | ❌ 소멸 | `systemd-run` 과도 유닛 | `start-redpanda.sh` / `start-bridge.sh` 가 재생성 |
| `/tmp` 스크래치 | ❌ 소멸 | 배포 중 임시 추출물 | 신경 안 씀 |

핵심: **시스템 경로는 전부 홈을 가리키는 심링크이거나 과도 유닛**이라, 소멸해도
`start-all.sh` 하나로 홈에서 다시 세워진다. 레드판다 **데이터**(`redpanda-data/`)는
홈에 있어 교체 후에도 유지된다(토픽·오프셋 보존).

### 신규 프로비저닝 체크리스트 (VM 교체 직후)

```bash
# 1) 홈 트리 확인 (코드·vendor 가 그대로인지)
ls ~/workspace/orchestrator/scripts/start-all.sh ~/workspace/orchestrator/vendor/redpanda-root/opt/redpanda/bin/rpk

# 2) 홈에서 전부 재구성: 바이너리 심링크(/opt, /usr/local/bin) + 두 systemd 유닛 + 브리지
bash ~/workspace/orchestrator/scripts/start-all.sh

# 3) 헬스체크
rpk cluster health | grep "Healthy:.*true"          # 브로커
systemctl is-active praxis-redpanda praxis-discord-bridge   # 유닛 둘 다 active
cat /proc/$(cat ~/workspace/orchestrator/state/redpanda.pid)/cgroup | grep system.slice  # 임시 cgroup 아님
ls -l /opt/redpanda /usr/local/bin/rpk              # 심링크 재생성 확인
```

`start-all.sh` 는 멱등이다: 이미 살아 있으면 건너뛴다. 그래서 교체 직후든 아니든
안전하게 돌릴 수 있고, 자동복구 크론이 10분마다 이 스크립트를 부른다.

### 자동복구 크론 (실측, 2026-12-06)

`orchestrator-autorecover`(`interval@10m`, `goal:redpanda-discord`)가 10분마다
`start-all.sh` 를 실행해 유닛이 사라졌으면 다시 세운다. **새벽 내내 정상 동작했다**:
07:06·07:16·07:26·07:36·07:46 회차 모두 둘 다 내려가 있어 재기동했고 전부 succeeded.

**한계(구조적)**: VM 교체 간격이 8~10분이라 복구 주기(10분)와 거의 같다 → 교체 직후
**최대 10분 공백**이 생긴다. 그 사이 두 프로세스가 함께 내려가 있다. 승관님이 2026-12-06
08:08 에 주기를 10분 유지(C)로 정했다. 공백을 줄이려면 주기를 2분으로 올리거나(크론 변경,
승인 필요) 교체 자체를 줄여야 한다.

## 자주 겪는 것

- **`apt update` 403** — 이 환경은 프록시로 막혀 .deb 직접 설치만 된다. redpanda 는
  `ensure-redpanda.sh` 가 홈 트리(`vendor/redpanda-root`)에서 보장한다.
- **`rpk` 출력** — pretty JSON 이다. 파이프로 읽을 땐 `| jq -c '.'`.
- **여러 채팅이 같은 체크아웃을 쓴다** — deploy.sh 는 `git archive` 로 HEAD 를 안 움직인다.
  한 PR 은 한 채팅만 맡는다(PR 동시 편집은 꼬인다).
