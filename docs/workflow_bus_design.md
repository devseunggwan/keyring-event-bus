# Work-bus design: side chats ↔ orchestration

## 1. Problem

Before the bus, work state was spread across three places:

- The console created and handed off side chats **by hand** with `chat_create` /
  `chat_send_message`.
- The dispatch queue was a **file** (`state/dispatch.queue.jsonl`). Whether a
  task had been consumed was tracked only by counting lines, so duplicates and
  gaps happened.
- Results were published by work chats to `orchestration.results`, but **nothing
  watched that topic.** The console had to recall them from memory, and when
  memory blurred a result was buried and its work chat was never deleted.

The core flaw: **the source of truth for handing off work was files and human
memory, not the bus.**

## 2. Target structure

Task creation, dispatch, progress, results and collection all flow as **bus
events**; files remain only as human-readable caches and audit trails. The
console still makes the final call that actually creates a side chat (a tool
call), but **what to create and when is decided by the bus.**

```
                 (user / Discord request)
                        │
                orchestration.tasks           ← request intake (bridge, console)
                        │  triage.sh
                orchestration.triage          ← lane (research/build/ops/decision/external)
                        │  dispatcher.py
        ┌───────────────┴────────────────┐
  (decision/external)              (research/build/ops)
orchestration.decision_requests   orchestration.dispatch   ← dispatch event (state=queued)
        │  discord_bridge.py               │  dispatch-watch (hook)
   q-keyring thread                       │  wake → console
        │                                 │
orchestration.decisions            orchestration.chat_events ← chat lifecycle (created/dispatched/closed)
        │                                 │  (console publishes after chat_create)
        └────────────► work runs ◄────────┘
                        │  router.sh publish-result
                orchestration.results         ← result (status/summary/chat_id)
                        │  results-watch (hook)
                        └─ wake → console: reply in thread + chat_delete
```

## 3. Topics

Seven topics in total, adding **`orchestration.dispatch`** and
**`orchestration.chat_events`** to the original five.

| Topic | Key | Written by | Required fields | State meaning |
|---|---|---|---|---|
| `orchestration.tasks` | task_id | bridge, console | task_id, title | request received |
| `orchestration.triage` | task_id | triage.sh | task_id, lane, partition, offset | lane decided |
| `orchestration.dispatch` | task_id | dispatcher.py, console | task_id, lane, state, idempotency_key | `queued` (awaiting dispatch) |
| `orchestration.chat_events` | task_id | console | task_id, event, chat_id | `created` / `dispatched` / `closed` |
| `orchestration.decision_requests` | request_id | dispatcher, console, work chats | request_id, task_id, title | question awaiting post |
| `orchestration.decisions` | task_id | discord_bridge | task_id, decision | answer collected |
| `orchestration.results` | task_id | work chats | task_id, status, summary, chat_id | result |

**Why key = task_id**: events for the same task land on the same partition, so
their order is preserved. `router.sh` extracts `.task_id // .request_id` as the
key automatically.

**Why `dispatch` is separate**: between triage (a verdict) and actual dispatch
(creating a chat) there is an independent "awaiting dispatch" state. Reusing the
triage topic as the dispatch signal couples the consumption speeds of the two.
Separating them lets dispatch be tracked, retried and audited on its own offset.

**Why `chat_events` exists**: whether a chat was created or deleted needs to be
on the bus so that a "result came back but the chat was never deleted" state can
be found from the bus alone. That is the basis for detecting a missed cleanup.

## 4. Task state machine

```
            tasks
              │
          triage(lane)
              │
        ┌─────┴─────┐
   decision/external   research/build/ops
        │                   │
  decision_requests     dispatch(state=queued)
        │                   │  dispatch-watch wake
   decisions            chat_events(created→dispatched)
        │                   │
        └────────► work runs ◄────────┘
                        │
              ┌─────────┼──────────┐
        results(done) results(failed) (needs_user → repost decision_requests)
              │
     results-watch wake → console: reply in thread + chat_events(closed) + chat_delete
```

| State | Recorded in | Event |
|---|---|---|
| queued | `orchestration.dispatch` | `state:"queued"` |
| dispatched | `orchestration.chat_events` | `event:"dispatched"`, includes chat_id |
| in_progress | (inside the work chat) | optional chat_events `event:"progress"` |
| needs_user | `orchestration.decision_requests` | question posted |
| done/failed | `orchestration.results` | `status:"done"/"failed"` |
| closed | `orchestration.chat_events` | `event:"closed"` + dispatched.jsonl status=closed |

## 5. Where side chats meet the bus (working around tool limits)

Constraint: **hook workers have no `chat_create` / `chat_send_message` tools**, so
a hook cannot create a chat itself.

Workaround (current):

1. `dispatcher.py` publishes a `state:queued` event to `orchestration.dispatch`.
2. `dispatch-watch` (10s) follows the dispatch topic per partition offset and
   **wakes the console** with the new events (payload carries `dispatch_events[]`).
3. **The console** creates the chat with `chat_create` + `chat_send_message`, then
   publishes `created`/`dispatched` to `orchestration.chat_events`.
4. The work chat, when done, publishes its result to `orchestration.results`.

So the bus decides *what to dispatch*; only the tool call is done by the console.
The part where a person used to dig through a queue file from memory is gone.

> Future (if the tools open up): a dedicated dispatch service could publish
> `chat_events` itself. For now the console is the only holder of chat tools, so
> this one step stays manual.

## 6. Result collection, missed-work detection, dedup

- **Collection**: `results-watch` (15s) follows the results topic per partition
  offset and wakes the console with each new result. The console replies in the
  Discord thread and deletes the chat.
- **Missed-work detection (two layers)**:
  1. `audit_missing_questions.py` + `missing-question-watch` — flag a result that
     asks for a decision (or an assumption to confirm) when no decision request
     reached the bus.
  2. `results-watch` itself — if a result comes back and the console does not
     collect it, the wake keeps firing until it is closed.
- **Dedup**:
  - dispatch events carry `idempotency_key = triage:<partition>:<offset>`;
    dispatcher uses `dispatcher.seen.json` and the hook skips task_ids already in
    `dispatched.jsonl`.
  - `results-watch` filters out task_ids already `status=closed` in
    `dispatched.jsonl`, so it does not re-wake an already-cleaned result.

## 7. Failure recovery

- **Offset pointers**: read position and processed position are separate.
  `dispatched.jsonl` is the source of truth for "this was handed out". The
  dispatch watcher keeps three things in `$KEYRING_HOOK_STATE`:
  - `orchestrator_dispatch.read.json` — how far it has read (advances with what
    was read, independent of processing, so one stuck task cannot hide a later
    one);
  - `orchestrator_dispatch.pending.json` — the durable list of queued events not
    yet recorded in `dispatched.jsonl`;
  - `orchestrator_dispatch.processed.json` — display value (per partition, the
    lowest pending offset, or the read position when nothing is pending).

  These live in the home dir and survive a VM replacement.
- **Restart**: `scripts/start-all.sh` (Redpanda + bridge). Hooks resume from the
  runtime.
- **No loss on a lost wake (fixed 2026-12-05)**: the previous dispatch hook
  advanced the pointer to the high watermark *before* firing `wake`. If the
  console did not finish dispatching (chat_create + brief + record-dispatch)
  before any interruption, that event was never re-announced — the wake was
  treated as the completion. Now the pointer only advances after a dispatch is
  actually recorded, so an un-dispatched event is re-read and re-woken on the
  next poll (at-least-once, zero loss). Duplicates are absorbed by
  `dispatched.jsonl`. Re-alert is throttled: 120s while waiting, 900s after a
  `dispatch_failures` flag past the 300s grace.
- **Empty-session detection (fixed 2026-12-05)**: `chat_create` and
  `chat_send_message` are two steps, so a failure between them can leave a chat
  shell with no brief. `orchestration.chat_events` now carries `created` /
  `dispatched` / `closed` / `abandoned`; `scripts/empty_session_scan.py` +
  `empty-session-watch` (90s) flag a `created` with no `dispatched` within the
  grace window. `scripts/record_dispatch.py` refuses to record a dispatch
  without `--verified` (brief delivery checked), so a shell chat is never
  recorded as a success.
- **Broker down**: on a failed describe, `silent` and leave the pointer. When the
  broker returns, reading continues.
- **Backfill**: when introducing a topic, tasks that existed only in the old
  queue file are published once with `router.sh publish-dispatch`.
- **Decision-question result reply gap (fixed 2026-12-06)**: `publish-request`
  decision questions are registered only in `state["questions"]` (keyed by
  `request_id`, with a `task_id` field) — never in `state["requests"]`. The old
  `_resolve_request` scanned only `requests`, so a result for a decision question
  matched nothing: the reply path was skipped and only the result offset
  advanced. `_resolve_request` now falls back to `questions` (matching both the
  `request_id` key and the `task_id` field, exact then longest-prefix suffix) and
  returns `from_questions`. `_reply_result_sync` then replies into that question's
  `thread_id`. If the thread is already past `cleanup_due` or `cleaned`, it does
  not post (avoids 404) and only logs.
- **Thread lifetime vs. result timing (fixed 2026-12-06)**: a 5-minute
  `cleanup_due` set at answer time was shorter than a slow result, so the thread
  could be deleted before its result arrived and the reply was lost. Now
  `mark_answered` sets `result_pending` + `hold_until` (30-minute cap) instead of
  `cleanup_due`; the thread is kept until `_reply_result_sync` posts the result
  into it, which then sets `cleanup_due` (+5 min). `cleanup_threads` deletes on
  `cleanup_due`, or on `hold_until` if no result ever arrives.

## 8. Retained decisions

- Discord decision questions go to a single `q-keyring` channel as threads.
- Result notifications are replied into the request thread with a confirm button.
- Offset-pointer reading applies to dispatch and results the same way it does to
  triage and decisions.
- A follow-up result whose `task_id` is a parent request plus a suffix
  (`req-A-fix`) is matched to the parent by longest prefix and collected into the
  parent's result thread.

## 9. Files changed

| File | Change |
|---|---|
| `scripts/router.sh` | add `publish-dispatch`, `publish-chat-event`; add `chat-created/-dispatched/-closed/-abandoned`, `record-dispatch`; key every produce by task_id |
| `scripts/dispatcher.py` | publish `state:queued` to the dispatch topic (queue file kept as compat cache); triage offset pointer + test-prefix skip; rotate queue files |
| `scripts/triage.sh` | tasks offset pointer + test-prefix skip |
| `scripts/consume_new.py` | new. offset-pointer reader that never advances state itself |
| `scripts/dispatch_watch.py` | new. dispatch verdict engine with read/processed pointer separation and re-alert throttle |
| `scripts/chat_event.py` | new. emit chat lifecycle events |
| `scripts/record_dispatch.py` | new. dispatch record gate (`--verified` required) |
| `scripts/empty_session_scan.py` | new. created-without-dispatched detector |
| `scripts/maintenance.sh` | new. log rotation, stale pid, old backup cleanup (daily guard in pipeline) |
| `tests/decision_result_reply_test.py` | new. regression test for decision-question result reply matching + thread lifetime |
| `scripts/console_snapshot.sh` | handoff note now carries atomic-dispatch rule + empty-session list |
| `scripts/discord_bridge.py` | follow-up result suffix matching + `result_msgs` TTL prune |
| `hooks/routing/dispatch-watch` | queue-line count → dispatch-topic offset pointer (delegates to `dispatch_watch.py`) |
| `hooks/recovery/results-watch` | new. result-topic collection wake |
| `hooks/recovery/empty-session-watch` | new. empty-session detection wake |
