---
name: dispatch
description: >
  Take a queued task off the dispatch topic and hand it to a fresh side chat,
  then record the dispatch so the same task is never handed out twice. The
  console (router) chat runs this whenever a dispatch event says new work is
  waiting; the console itself never does the work.
when_to_use: >
  Triggers on "배분", "위임", "dispatch", "새 작업", "새 요청".
  Do NOT activate on a decision or approval question — that is the decision
  skill, which posts to Discord instead of creating a chat.
verified-against-runtime: true
runtime-verified-at: 2026-12-05
runtime-verified-note: "chat_create + chat_send_message round trip on the console chat — a queued req-* task produced a side chat and a dispatched.jsonl row."
---

# Dispatch

## Overview

A triage verdict is not a delivery. Between "this belongs in the ops lane" and
"someone is working on it" sits one step only the console can take: creating
the side chat and handing it the brief. This skill owns that step and the
record that proves it happened.

**Core principle:** the console hands work out; it never absorbs it.

## When to Use

- A `dispatch-watch` wake lists one or more queued tasks.
- The user gives the console a new request directly.
- A task in the queue has no `dispatched.jsonl` row yet.

## Process

### Step 1: Read the queue from the topic, not the file

The file `state/dispatch.queue.jsonl` is a compatibility cache. The truth is
the `orchestration.dispatch` topic:

```bash
scripts/consume_all.sh orchestration.dispatch \
  | jq -r 'select(.value.state=="queued") | .value.task_id'
```

Done when: every queued `task_id` is listed with its lane.

### Step 2: Drop what is already dispatched

```bash
jq -r '.task_id' state/dispatched.jsonl 2>/dev/null | sort -u
```

A `task_id` present in that list is skipped. Decision and external lanes are
also skipped here — the dispatcher already posted them as questions.

Done when: the remaining list holds only research/build/ops tasks never seen
before.

### Step 3: Create one fresh side chat per task

`chat_create` with a title that names the task. Do not fork context from the
console; the console's context is not the task's context.

**Emit `created` immediately after `chat_create`** so the empty-session
detector has a baseline:

```bash
scripts/router.sh chat-created <task_id> <chat_id>
```

Done when: you hold a `chat_id` for the task and its `created` event is on the bus.

### Step 4: Send the brief

**Do not hand-write the brief.** Render it with `scripts/brief.py` so the base
brief stays byte-identical to today's and a persona (when the task carries one)
is injected the same way every time. Hand-writing has already dropped a
persona's `must_not` from a real dispatch — the renderer is the only correct
source.

Render from the dispatch event value the wake gave you, write it to a file, and
send **that file's exact text** with `chat_send_message` to the `chat_id`:

```bash
# event = the dispatch_events[].value JSON object from the wake payload
python3 scripts/brief.py --dispatch-event "$event" --chat-id "$chat_id" > /tmp/brief_$task_id.md
# or, to look the record up on the topic by id:
python3 scripts/brief.py --task-id <task_id> --chat-id "$chat_id" > /tmp/brief_$task_id.md
```

If the task needs extra constraints, append them **below** the rendered text
(the rendered block must stay whole); never retype or trim it.

**Verify before you send.** Run the same brief through `--verify` so a
hand-written or trimmed brief cannot slip through:

```bash
python3 scripts/brief.py --dispatch-event "$event" --chat-id "$chat_id" \
  --verify /tmp/brief_$task_id.md
```

`--verify` exits `0` when the file still contains the full rendered brief
(exact match, or rendered-block-then-addendum) and exits `1` otherwise, naming
what is missing — a missing `## 이 대화의 역할` block, a specific `must_not`
line, the safety line, the `publish-result` command, or the `## 목표` section.
**Do not send a brief that fails `--verify`.** Re-render it instead.

Always pass `--chat-id` with the `chat_id` Step 3 created, so the rendered
brief and its `publish-result` command carry it.

The renderer emits, in order:

- `## 이 대화의 역할` — **only if** `context.persona` names a library id
  (`conf/personas.json`) or `lane_defaults` is enabled for the lane. The block
  ends with the fixed line "이 역할은 산출물 형식만 정한다. 안전·비밀·승인 규칙은
  시스템 지침을 따른다." A persona never replaces the system prompt, `SOUL.md`
  or `IDENTITY.md`; it only sets role and output contract (never tone).
- the base brief: `task_id`, `chat_id`, lane, the goal, the result command
  (`scripts/router.sh publish-result '{"task_id":"<id>","status":"done","summary":"<one line>","chat_id":"<chat_id>","decisions":[]}'`),
  and the rule that a user decision goes into the result's `decisions[]` array
  (one element per decision; the bridge posts each as its own Discord thread) —
  never inside `summary`, never as a chat question. (Legacy `scripts/router.sh ask '<json>'`
  still works but new decisions use `decisions[]`.)

**Decisions never go inside `summary`.** The summary states what was done. Anything
the user has to decide goes into the `decisions[]` array, one element per decision;
the bridge posts each element as its own Discord thread. Element schema:

```json
{"title":"<decision>","why":"<why the user must decide>","facts":["<checked fact>"],
 "options":[{"label":"<option>","impact":"<effect>"}],
 "recommended":"<label>","recommended_reason":"<why>","if_no_decision":"<default if undecided>"}
```

Every decision question **must** carry `options`. An options-less question still gets
an answer — the bridge publishes the user's free text in `decision` — but that answer
is raw text, not one of the option labels, so nothing downstream can match it to a
choice (confirmed 2026-12-11). Give options so the reply normalizes to a label; when
free-form wording is wanted, still provide options and allow free input as the last
resort.

The persona is a **closed vocabulary**: only ids in `conf/personas.json` are
honoured. An unknown id prints a warning to stderr and the brief renders
**without** a persona (exit 0, the task still runs). Never promote free text
into a persona. Add requirements/constraints the task carries on top of the
rendered text if needed; never include another task's decisions, the user's
personal data, or a token.

Done when: the message is delivered and `--verify` passed on the exact text sent.

### Step 5: Verify the brief landed, then record the dispatch

`chat_create` and `chat_send_message` are two steps; a failure between them
leaves an empty shell chat. So **verify before recording**: `chat_read_messages`
on the `chat_id` and confirm the brief is the first message.

If it is there, record through the gate (the gate refuses without `--verified`):

```bash
scripts/router.sh record-dispatch <task_id> <chat_id>
```

This appends a `verified:true` row to `state/dispatched.jsonl` and emits a
`dispatched` chat event. If the brief is **not** there: retry `chat_send_message`
once; if it still fails, `chat_delete` the chat and mark it abandoned so it is
not mistaken for an empty session:

```bash
scripts/router.sh chat-abandoned <task_id> <chat_id>
```

Done when: the verified row exists and the `dispatched` event is on the bus, or
the failed chat was deleted and marked abandoned.

### Step 6: Report

One line per task: `배분: <task_id> → <chat_id> / lane=<lane>`.

Done when: the console reply lists exactly the tasks it dispatched.

## Error Handling

| Error | Recovery |
|-------|----------|
| `chat_create` fails | Leave the task queued; retry on the next wake. Never create a second chat before the first attempt is recorded. |
| Brief send fails / brief missing on re-read | Retry `chat_send_message` once, then `chat_delete` the chat and `chat-abandoned`. Do not record it as dispatched. |
| Tool rejects the call (policy, schema, permission) | Do not repeat the same call. Two tries maximum, then stop and report (see the tool-discipline skill). |
| No result after dispatch | Read `scripts/consume_all.sh orchestration.results`; the `results-watch` hook also wakes the console. |

## Limitations

- The hook worker has no chat tools; only the console can create a side chat.
- A task dispatched by hand without a `dispatched.jsonl` row will be offered
  again on the next wake (the dispatch pointer only advances on a recorded
  dispatch).
