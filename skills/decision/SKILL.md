---
name: decision
description: >
  Publish a decision question the user must answer to the Discord q-keyring
  thread, then recover the answer from the decisions topic and apply it to the
  document or task it belongs to. Used by any work chat or the console.
when_to_use: >
  Triggers on "결정 질문", "선택지", "정해 주세요", "물어봐", "디스코드 스레드".
  Do NOT activate on a simple acknowledgement ("진행할까요?" with no real
  options) — those are not decisions.
verified-against-runtime: true
runtime-verified-at: 2026-12-05
runtime-verified-note: "router.sh ask → discord_bridge posted a q-keyring thread; a button answer landed in orchestration.decisions with question_no 100041."
---

# Decision

## Overview

A decision the user has to make must reach them as a real question with
options, not as prose buried in a work chat. This skill takes the decision to
Discord, recovers the answer, and writes the answer back where it matters.

**Core principle:** the chat never decides for the user, and it never asks the
user in the chat.

## When to Use

- A work chat hits a fork only the user can settle (which option, which scope,
  whether to proceed on an external action).
- The console receives a `decision-watch` wake with a new answer.
- The dispatcher put a task in the decision or external lane.

## Process

### Step 1: Write the question

Fill the v2 fields. Anything left blank is a question the user cannot answer
well:

```json
{
  "task_id": "<id>",
  "title": "<short question>",
  "why": "<background>",
  "facts": ["<checked fact>"],
  "options": [{"label": "<A>", "impact": "<what choosing A does>"}],
  "recommended": "<label>",
  "recommended_reason": "<why>",
  "if_no_decision": "<what happens if unanswered>",
  "deadline": "<ISO or empty>",
  "session": "<work chat name>"
}
```

Done when: every option has a label and an impact.

**`options` is mandatory.** An options-less question still gets an answer: the bridge
publishes whatever the user types as free text in `decision`, and Step 3's recovery
command reads that value, so a free-text reply is received fine. What it does not give
you is a **choice you can match**: the answer is raw text, not one of the option labels,
so anything downstream that keys on a label cannot consume it (confirmed 2026-12-11 —
a free-text answer sat in `decision` while `answer` stayed empty). Provide options so
the reply normalizes to a label; when a question is exploratory, still give options and
allow free input as the last resort.

**Decisions that surface while a task finishes go through the result, not a chat line.**
Put them in the result's `decisions[]` array (one element per decision, same schema as
above); the bridge posts each as its own thread. Never fold a decision into the result
`summary`.

### Step 2: Publish

```bash
scripts/router.sh ask '<json>'
```

It prints the `request_id`. The bridge reads
`orchestration.decision_requests`, opens a public thread in `q-keyring`, and
posts the form plus buttons there.

Done when: `state/discord_bridge.json` has `questions[<request_id>]` with a
`message_id` and `thread_id`, or the bridge log shows `posted`.

### Step 3: Recover the answer

The answer arrives on `orchestration.decisions` and the `decision-watch` hook
wakes the console:

```bash
scripts/consume_all.sh orchestration.decisions \
  | jq -r 'select(.value.task_id=="<id>") | .value | "\(.question_no) \(.decision)"'
```

Both a button choice and a free-text reply count.

Done when: the answer for the `request_id` is known.

### Step 4: Apply and record

- Change the document's pending marker to
  `✅ 확정: <value> (<time>, <request_id>, Q<question_no>)`.
- Keep unanswered items marked `⏳ 대기`; never fill them in by guessing.
- If the topic answer and the console summary disagree, the topic wins; note
  the difference in the result summary.

Done when: the document and the bus agree.

## Error Handling

| Error | Recovery |
|-------|----------|
| Question never posted | The bridge keeps its offset and retries next poll; republish only if `questions` never gains the key. |
| User has not answered | Leave the thread alone; it is deleted 5 minutes after an answer, never before. |
| `ask` prints no id | Missing `task_id`; add it and republish. |

## Limitations

- One Discord modal holds at most 5 questions; split beyond that.
- The bridge only deletes a thread after an answer; an unanswered thread stays.
