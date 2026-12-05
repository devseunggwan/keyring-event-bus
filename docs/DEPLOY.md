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
   start-bridge(systemd)).
7. **헬스체크** — 브로커 healthy · 브리지 alive · 훅 enabled 로드/폴 갱신.
8. **실패 시 자동 롤백** — 스냅샷 복원 → 재기동 → 헬스체크. 롤백도 실패하면 수동 복구.

**멱등**: 같은 ref 면 파일이 그대로이고, 재기동은 이미 떠 있으면 건너뛴다. 여러 번 돌려도 안전하다.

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

## 자주 겪는 것

- **`apt update` 403** — 이 환경은 프록시로 막혀 .deb 직접 설치만 된다. redpanda 는
  `ensure-redpanda.sh` 가 홈 트리(`vendor/redpanda-root`)에서 보장한다.
- **`rpk` 출력** — pretty JSON 이다. 파이프로 읽을 땐 `| jq -c '.'`.
- **여러 채팅이 같은 체크아웃을 쓴다** — deploy.sh 는 `git archive` 로 HEAD 를 안 움직인다.
  한 PR 은 한 채팅만 맡는다(PR 동시 편집은 꼬인다).
