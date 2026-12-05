---
name: results
description: >
  Collect finished task results from the results topic, post them back to the
  originating Discord thread, and delete the work chat only after the result is
  confirmed on the bus.
when_to_use: >
  Triggers on "결과 회수", "결과 발행", "작업 종료", "채팅 정리".
  Do NOT activate on posting a decision question — that is the decision skill.
verified-against-runtime: true
runtime-verified-at: 2026-12-05
runtime-verified-note: "orchestration_results_watch woke the console on a new results record; publish-result with chat_id then closed the work chat."
---

# Results

## Overview

A result that nobody reads is work thrown away, and a work chat that nobody
closes is a leak. This skill closes the loop: publish → wake → recover → reply
→ delete.

**Core principle:** a work chat is deleted only after its result is on the bus.

## When to Use

- A work chat finishes a task.
- The console receives a `results-watch` wake.
- The console is sweeping for result-published chats still alive.

## Process

### Step 1: Publish the result (work chat)

```bash
scripts/router.sh publish-result \
  '{"task_id":"<id>","status":"done","summary":"<one line>","chat_id":"<my chat_id>"}'
```

`status` is `done` or `failed`. Separate what was actually done from what was
not checked. Never publish a "done" for work that did not happen.

Done when: `scripts/consume_all.sh orchestration.results` shows the record.

### Step 2: Confirm before deleting (work chat)

```bash
scripts/consume_all.sh orchestration.results \
  | jq -rs 'map(.value|fromjson)|map(select(.task_id=="<id>"))|length'
```

Done when: the count is at least 1. Only then `chat_delete` your own chat. If
publishing failed, keep the chat and report the failure.

### Step 3: Recover and reply (console)

`results-watch` delivers new result records. For each:

- reply in the originating Discord thread (the bridge does this for `req-*`
  requests; the console does it for the rest),
- `chat_delete` the work chat named by the result's `chat_id`, or the one in
  `state/dispatched.jsonl`,
- record closure:

```bash
scripts/router.sh publish-chat-event '{"task_id":"<id>","event":"closed","chat_id":"<chat_id>"}'
```

Done when: the thread has the reply and the chat is gone.

## Error Handling

| Error | Recovery |
|-------|----------|
| `publish-result` exits non-zero | Do not delete the chat. Report failure and keep the chat for diagnosis. |
| Result arrives but chat is gone | Already closed; skip. |
| Bridge already replied | Do not double-post; check the thread first. |

## Limitations

- The bridge handles reply/delete for `req-*` requests only; other results are
  the console's job.
