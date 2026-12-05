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
- **No duplicate result wake-ups**: the results hook skips `task_id`s already
  closed in `state/dispatched.jsonl`. A follow-up result (`req-A-fix`) is matched
  to its parent request by longest prefix.
- **Missing-question audit**: `audit_missing_questions.py` flags results that
  ask for a decision but never posted a decision request. It detects only; it
  does not post a question by itself.

## Tool-failure discipline

A deterministic rejection (policy, permission, schema) does not change on
retry. The console follows one rule: retry at most once, then change the input
or stop; three failures in a row means stop and report what was tried, what was
blocked, and what alternatives remain. Only transient conditions (timeout,
broker not yet up, dropped gateway) justify another try, and then only after
changing something.

## Not covered here

Deployment-specific chat ids, decision numbers, and the console's own handoff
procedure are runtime state, not part of this repository.
