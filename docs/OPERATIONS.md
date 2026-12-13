# Operations

This document explains how the harness runs as a system: what each process
does, how a request flows through it, how decisions leave the machine, and how
the whole thing recovers after a restart. It describes the design, not any one
deployment's identifiers.

## Processes

| Process | Started by | Role |
|---------|-----------|------|
| Redpanda | `scripts/start-redpanda.sh` | single local broker holding the topics |
| Discord bridge | `scripts/discord_bridge.py` | posts decision questions to Discord, reads answers back |
| Pipeline | `scripts/pipeline.sh` | tasks → triage → dispatch, run by the dispatch hook |
| Hooks | host runtime | poll loops that wake the console (see `hooks/`) |
| Console chat | the user's assistant runtime | the only actor that can create side chats |

`scripts/start-all.sh` brings up Redpanda and the bridge and is idempotent: if
they are already healthy it skips them. State, logs and Redpanda data live under
the checkout and are gitignored, so a restart reuses them.

## Request lifecycle

```
q-keyring message
  → bridge produces orchestration.tasks (task_id = req-<message_id>)
  → dispatch-watch runs pipeline: triage.sh assigns a lane, dispatcher.py routes
      · research / build / ops → orchestration.dispatch (state=queued)
      · decision / external    → orchestration.decision_requests → Discord
  → dispatch-watch wakes the console ("N new tasks to dispatch")
  → console creates a side chat and hands over the brief
  → the work chat publishes orchestration.results
  → results-watch wakes the console; the bridge replies in the request thread
  → console deletes the finished work chat
```

The one manual step is creating the side chat: hooks have no chat tools, so the
console is the only component that can do it. Everything about *what* to
dispatch and *when* is decided by the bus.

## Result payload

A result published with `router.sh publish-result` is a JSON object. The two
body fields are used differently, and the difference matters:

| Field | Where it goes | What to put there |
|-------|---------------|-------------------|
| `summary` | The Discord thread title (truncated to ~60 chars) and the first line of the embed description | A short one-line takeaway — what was done |
| `detail` | Appended after `summary` in the embed description, split across several embeds if it exceeds 4096 chars | The full long report — what changed, why, verification, remaining risks |

Putting the long report only in `summary` means the thread shows just the short
takeaway: `summary` doubles as the title source, so a short summary silently
drops the detail. When a task has a real report to deliver, keep `summary`
short and put the body in `detail`. `detail` is optional — a result without it
behaves exactly as before.

`publish-result` prints a warning to stderr when `status=done`, `summary` is
under 200 characters, and no `detail` is given. It does not block the publish;
it only makes the thin report visible so it can be fixed.

## Lanes

| Lane | Handling |
|------|----------|
| `decision` | post a decision question to Discord instead of acting |
| `external` | post an approval question first; do nothing until approved |
| `research` / `build` / `ops` | dispatch to a side chat |

A task with explicit `decision_points` is forced to the `decision` lane unless
it is `external`.

## Decisions in Discord

Decision questions go out as threads under a single channel (default
`q-keyring`, override with `DISCORD_DECISION_CHANNEL`). Each question has one
button per option plus a free-text button. An answer is read back and produced
to `orchestration.decisions`, and the routing hooks wake the console. Results
for Discord-originated requests are replied into the request's thread with a
confirm button that deletes the message.

### Decision lifecycle (deadline, reminder, default)

A question can carry `deadline` and `if_no_decision` in its ask-v2 payload. The
bridge records both at post time (`deadline_ts` epoch and a `lifecycle` counter
on the question record) and, on every poll, runs `process_decision_lifecycle`
(pure judgement in `scripts/decision_lifecycle.py`):

```
question posted ──▶ answered? ──▶ answer read → orchestration.decisions → cleanup
        │
        └─ deadline passes, still unanswered
              │
              ├─ thread already gone? ──▶ expire (no reminder, avoids 404)
              │
              ├─ reminders < 3 ──▶ re-alert in the SAME thread ("아직 안 정하셨어요",
              │        at most 3, then every 6h) → state/decision_overdue.jsonl
              │
              └─ reminders spent + 6h grace ──▶ apply if_no_decision
                       ├─ proceed / abort on a SAFE decision → produce decisions
                       │     with source "auto:if_no_decision" and close the thread
                       └─ hold, or the decision is irreversible → HOLD only
                             (thread + buttons stay; a human still decides)
```

Rules:

- **Reminders**: first one right after the deadline, then at most once every
  `REMINDER_INTERVAL_SECS` (6h), capped at `MAX_REMINDERS` (3). The count lives
  in the question's `lifecycle.reminders_sent`; once spent the bridge stops
  reminding and waits one `FINAL_GRACE_SECS` (6h) before applying a default.
- **`if_no_decision`**: parsed to `proceed` / `abort` / `hold`. `proceed` runs
  the recommended option, `abort` cancels, `hold` keeps waiting. An unreadable
  or missing value is treated as `hold`.
- **Irreversible guard**: if the question touches money, accounts, credentials,
  deletion, deploy/merge/push, publishing or a contract (title, why, facts or
  options), the default is **never** auto-applied — it holds for a human. The
  overdue log records `irreversible: true` and `auto_blocked: true`.
- **Expired threads**: if the thread is already deleted (404), the bridge does
  not try to re-alert; it marks the question `expired`/`cleaned` so it drops out
  of tracking without a 404 loop.
- Every reminder, expiry, hold and auto-application is appended to
  `state/decision_overdue.jsonl` for audit.

## Recovery

- **Survives a restart**: `redpanda-data`, config, topics, code, the token file.
- **Dies with the machine**: the Redpanda and bridge processes.
- **Recover**: `scripts/start-all.sh`. Hooks resume from their offset pointers.

Offset pointers (per-partition offsets under `KEYRING_HOOK_STATE`) let each poll
loop resume without re-reading old records. The dispatch hook separates the read
position from the **processed** position: `orchestrator_dispatch.processed.json`
advances only to the contiguous point where a `task_id` is actually recorded in
`state/dispatched.jsonl` (or the record is a test prefix). A wake that never
became a recorded dispatch is re-read and re-woken on the next poll, so no
queued task is silently lost.

## 크론에서 버스 task 발행하기 (cron → bus glue)

예약 작업(크론)이 콘솔을 직접 깨우는 대신, **버스에 task 를 넣기만** 하면 배분·결과
회수·스레드 답장·채팅 정리 같은 기존 파이프라인의 이점을 그대로 받는다. 그 글루가
`scripts/cron_task.py` 다(또는 `router.sh cron-task`).

```bash
# 예약 작업 본문에서:
~/workspace/orchestrator/scripts/cron_task.py \
  --job-id repo-pr-triage \
  --title "레포 열린 PR 정리" \
  --lane ops \
  --body "keyring-event-bus 의 열린 PR·배포 헬스·미처리 결과를 점검한다"
# → orchestration.tasks 에 task_id=cron-repo-pr-triage-<YYYYMMDDHHMM> 로 발행된다.
#   이후는 평소처럼 dispatch-watch → triage → 배분 → 결과 회수.
```

- **task_id 규칙**: `cron-<job-id>-<YYYYMMDDHHMM>`(KST). 같은 예약 작업이 같은 분에
  두 번 발행해도 task_id 가 같아 멱등하게 다뤄진다.
- **lane**: `research`/`build`/`ops`/`decision`/`external`. 크론이 직접 지정하면 triage
  키워드 판정을 건너뛴다. 지정하지 않으면 `ops`.
- **--dry-run**: 발행하지 않고 완성된 payload 만 출력한다(스케줄 검증용).
- payload 모양은 브리지의 `_ingest` 와 같다(`task_id`/`title`/`goal`/`source`/
  `decision_points`/`context`). dispatcher 가 `context.goal` 을 배분 이벤트에 싣도록
  `goal` 을 `context` 에도 넣는다. `source=cron`, `job_id` 로 크론 출처를 남긴다.

### ⚠️ 교착 주의 — 인프라 크론은 버스에 의존하면 안 된다

**인프라 복구 크론(예: `orchestrator-autorecover`)은 절대 이 글루로 바꾸지 않는다.**

버스(레드판다)가 죽으면 이 스크립트가 넣은 task 도 처리할 주체가 없다. 인프라 크론의
존재 이유가 "버스가 죽었을 때 살리는 것"이므로, 그 크론이 버스에 의존하면 **버스가
죽었을 때 아무도 복구하지 못하는 교착**이 생긴다. 그래서:

- **인프라 크론**은 지금처럼 **직접** 생존 확인 + `scripts/start-all.sh` 를 돈다.
  이 글루를 부르지 않는다.
- **이 글루는 버스가 살아 있어야 의미 있는 일반 점검/정리 작업**에만 쓴다
  (예: 매일 07:00 "레포 열린 PR 정리", 배포 헬스체크, 미처리 결과 점검).

권장 2단 구조(인프라 크론을 굳이 확장한다면): ① 크론은 그대로 직접 인프라 생존 확인
+ 재기동 → ② **재기동이 필요 없을 때만** "정기 점검" task 를 이 글루로 발행. 즉
글루는 인프라 복구 경로의 **대체가 아니라 그 뒤에 붙는 부가 점검**이다.

## Guards

- **Idempotent dispatch**: each dispatch event carries
  `idempotency_key = triage:<partition>:<offset>`; the dispatch hook skips any
  `task_id` already recorded in `state/dispatched.jsonl`.
- **Dispatch record gate**: `record_dispatch.py` refuses to record a dispatch
  without `--verified`. The console checks the brief landed (`chat_read_messages`)
  before calling `router.sh record-dispatch`, so a chat shell with no brief is
  never recorded as a success.
- **Empty-session detection**: `empty_session_scan.py` + `empty-session-watch`
  flag a chat with a `created` event but no `dispatched` event within the grace
  window (default 180s). The console confirms, deletes it, and emits
  `chat-abandoned`.
- **Chat reaping (deletion safety)**: `chat_reaper.py` decides which side chats
  are safe to delete after their work publishes a result. It judges **per chat,
  not per result-task**, from three sources together: `orchestration.results`
  (a task with a result is finished), `state/dispatched.jsonl` (the
  chat↔task mapping) and `state/chat_closed.jsonl` (already-deleted chats).
  - A chat goes `ready` **only when every task bound to it has finished** —
    finished meaning it has a result in `orchestration.results` **or** a terminal
    `status` in `dispatched.jsonl` (`closed`/`cancelled`/`test-closed`/
    `abandoned`/`answered-*`).
  - **One chat can carry several tasks** (a follow-up instruction on the same
    topic). If even one of them is still running — dispatched but with no result
    and no terminal status — the chat is **held**, not deleted. The hold reason
    names the culprit: `active-task:<task_id>`.
  - `chat_id` is resolved from the `dispatched.jsonl` mapping first, and only
    falls back to the result's own `chat_id`. (Reading the result's `chat_id`
    first used to hold the protected console chat by mistake — same root cause:
    the reaper looked at chat↔task through only one source.)
  - Test prefixes (`test-`/`e2e-`/…) and placeholder `chat_id`s never make
    another chat held. `test-` chats are still cleaned up themselves.
  - This is the deletion-safety counterpart of the missing-result audit: both
    now read liveness from the same three sources.
- **No duplicate result wake-ups**: the results hook skips `task_id`s already
  closed in `state/dispatched.jsonl`. A follow-up result (`req-A-fix`) is matched
  to its parent request by longest prefix.
- **Missing-question audit**: `audit_missing_questions.py` flags results that
  ask for a decision but never posted a decision request. It detects only; it
  does not post a question by itself.
- **Decision expiry**: an unanswered question past its `deadline` is re-alerted
  in its own thread (max 3, 6h apart) and then has its `if_no_decision` applied
  — but only `proceed`/`abort` on a safe decision. Irreversible decisions
  (money, accounts, deploy, deletion) always hold for a human. `state/
  decision_overdue.jsonl` keeps the audit trail; a dead thread is expired, not
  re-alerted.
- **Missing-result audit**: `missing_result_scan.py` + `missing-result-watch`
  flag a task that was dispatched with `verified: true` and has no result in
  `orchestration.results`, judged by **chat liveness** so a still-running task is
  not a false positive:
  - a `closed`/`abandoned` record for the chat (in `orchestration.chat_events` or
    `state/chat_closed.jsonl`) → flagged, `reason = no-result-after-close`;
  - no close record and within the grace window (default 45 min) → in progress,
    excluded;
  - no close record and past the grace window → flagged, `reason =
    unknown-liveness` (the console confirms whether the chat is still alive).
  It excludes test prefixes, placeholder `chat_id`s, tasks with a result, tasks
  waiting in `orchestration.decision_requests`, and dispatches older than 24h. The
  same `task_id` re-alerts at most once per 30 min (`state/missing_results.seen`).
  It detects only; the console tells the owning work chat to publish its result.
  (2026-12-06: the original 600s grace flagged a legitimately long PR/deploy task
  that was still running — the liveness check fixes that.)

### dispatched.jsonl status 어휘 (single source of truth)

`state/dispatched.jsonl` 의 `status` 는 `scripts/status_vocab.py` 한 곳에서
정의하고, `missing_result_scan.py`(결과 누락 적발)와 `chat_reaper.py`(채팅 정리),
`record_dispatch.py`(배분 기록)가 그 모듈을 함께 import 해 판정·기록한다.
어휘를 각 스크립트에 따로 적지 않는다.

**규약: `dispatched.jsonl` 은 배분 시점에 `status` 를 반드시 남긴다.**
`record_dispatch.py` 가 배분 레코드에 `status: "dispatched"` 를 쓴다. status 가
없으면 결과 누락 적발기가 그 레코드를 '미상'으로 보고 적발하지 못해, "status 없이
사라진 작업"을 놓친다. 콘솔은 뒤에 종료 status(closed/answered-in-* 등)를 한 줄 더
남겨 닫는다. (마이그레이션 이전의 과거 status-없는 레코드는 백필하지 않고 경고로만
남긴다 — 추정으로 채우면 거짓 종료가 생긴다.)

판정 순서 (missing_result_scan):
1. 결과가 `orchestration.results` 에 있음 → 정상(무시).
2. 결과 없음 + `status` 가 종료 어휘 → 정상 종료(무시).
3. 결과 없음 + `status` 가 종료가 아님 → 적발.

| status 표기 | 분류 | 판정 |
|---|---|---|
| `dispatched` (배분 시 기본값) | 활성 | 유예·생존 판정에 따라 적발(탐지 대상) |
| `closed` / `cancelled` / `canceled` | 종료 | 결과 없어도 정상 |
| `test-closed` / `abandoned` 등 `*-closed` 및 `abandoned` | 종료 | 결과 없어도 정상 |
| `answered-in-chat` / `answered-in-console` / `answered-in-discord-thread` 등 `answered-in-*` | 종료 | 결과 없어도 정상(채팅에서 답하고 끝낸 작업) |
| `done` | **정상 완료(종료 아님)** | 결과가 results 에 **있어야** 정상. 없으면 결과 누락으로 적발 |
| `none` / 그 밖의 값 | 활성 | 유예·생존 판정에 따라 적발 |
| **필드 자체가 없음** | 판정 불가(과거 레코드) | **적발 안 함**, `warnings`(reason=`status-unknown`)에만 기록 |

**같은 task_id 가 여러 줄이면** 마지막 '비어있지 않은' `status` 를 쓴다(초기 배분
줄엔 status 가 없고, 뒤에 종료 status 를 담은 줄이 붙는다). status 필드가 한 번도
없던 레코드는 '미상'으로 보아 미종료로 단정하지 않는다 — 실제 데이터의 상당수가
status 없이 남아 있어, 이걸 미종료로 보면 대량 오탐이 난다(2026-12-06).

**콘솔이 새 종료 표기를 쓰기 시작하면 `scripts/status_vocab.py` 만 갱신한다.**
(예: `resolved-*`, `handled-*` 같은 새 접두를 쓰게 되면 `CLOSED_PREFIXES` 에 추가.)
`done` 을 종료 어휘에 넣지 말 것 — `done` 은 결과 발행이 전제다.

## Tool-failure discipline

A deterministic rejection (policy, permission, schema) does not change on
retry. The console follows one rule: retry at most once, then change the input
or stop; three failures in a row means stop and report what was tried, what was
blocked, and what alternatives remain. Only transient conditions (timeout,
broker not yet up, dropped gateway) justify another try, and then only after
changing something.

## Merge gate: CodeRabbit review before merge

No PR is merged before its CodeRabbit review is collected and classified.
The bot appears as `coderabbitai` / `coderabbitai[bot]`.

1. **Collect** every review signal on the PR:
   - inline comments: `GET repos/{o}/{r}/pulls/{n}/comments`
   - review bodies:  `GET repos/{o}/{r}/pulls/{n}/reviews`
   - general thread: `GET repos/{o}/{r}/issues/{n}/comments`
   Skip a signal if the bot did not post it.
2. **Classify** each finding:
   - **반드시 반영** — bug, security, data-integrity, logic defect (typically
     tagged `Major`/`Critical`). Must fix before merge.
   - **반영 권장** — quality, robustness, maintainability (`Minor` with a real
     effect). Fix if cheap; otherwise record why it is deferred.
   - **무시 가능** — style, false positive, or already handled elsewhere. Note
     the one-line reason.
3. **Must-fix present → do not merge.** Fix on the PR branch, push, and wait for
   the re-review. Do not dismiss the bot review to bypass a must-fix.
4. **Only minor/deferred or false positives → merge**, with one line per item
   saying why it is not blocking.
5. **Review still `in_progress` → wait** for it to finish. Cap the wait at 15
   minutes; after that, report the PR state instead of hanging.
6. **Rate-limited / `skipping` / `neutral` is NOT approval.** If CodeRabbit could
   not run (e.g. "Review rate limited"), the review did not happen — say so
   plainly. Merge only on an explicit owner authorization for that case, never
   by reading a skipped check as a pass.

One PR is owned by one chat. Do not edit another chat's PR branch; if two chats
share a checkout, work in an isolated clone so commits do not land on the wrong
branch.

## Not covered here

Deployment-specific chat ids, decision numbers, and the console's own handoff
procedure are runtime state, not part of this repository.
