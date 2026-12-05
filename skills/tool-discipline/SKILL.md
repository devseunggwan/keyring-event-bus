---
name: tool-discipline
description: >
  Stop a tool-failure retry loop: never repeat the same failing call more than
  twice, treat a rejection as deterministic, and after three failures stop and
  report what was tried, what is blocked and what is left.
when_to_use: >
  Triggers on "재시도", "도구 실패", "같은 호출 반복", "내부 구성 포함 거부",
  "retry loop".
  Do NOT activate on a transient timeout you have not yet retried once.
verified-against-runtime: true
runtime-verified-at: 2026-12-05
runtime-verified-note: "post-incident: a console loop repeated one rejected exec call 200+ times; this rule set is the fix and is mirrored into the console session start."
---

# Tool discipline

## Overview

On 2026-12-05 a console chat repeated one `exec` call that was rejected for
containing internal configuration. It repeated the same call more than 200
times and burned over 20 minutes of the user's time. The tool's own "do not
call this again" warning did not stop it. This skill is the fix.

**Core principle:** ask "would calling this again change the answer?" If not,
do not call it again.

## When to Use

- Any tool call fails or is rejected.
- A session starts or is handed off (re-read the rule).
- You notice yourself about to re-run a call that already failed.

## Process

### Step 1: Classify the failure

| Kind | Examples | Retry? |
|------|----------|--------|
| Deterministic rejection | policy/filter refusal, permission denied, schema/argument error, "do not call again" | No |
| Transient | timeout, broker not up, gateway drop | Yes, once, after changing a precondition |

Done when: the failure is labelled deterministic or transient.

### Step 2: Obey the two-try rule

Same input: at most one retry. A third call with the same input is a rule
violation. Change the input, the tool, or the path — or stop.

Done when: either a new approach is running or you have stopped.

### Step 3: Stop at three

Three consecutive failures toward one goal: stop retrying and report all three
in one message:

- (a) what was tried,
- (b) what blocked it,
- (c) what options remain.

Done when: the user (or the `q-keyring` thread) has the report.

## Error Handling

| Error | Recovery |
|-------|----------|
| Rejection says "internal configuration" | Do not try to rephrase to extract the same data. Use a legitimate other route or ask the user. |
| Tool warns "do not call again" | Stop immediately and switch approach. |
| Unsure if transient | Try once more with a changed precondition, then stop. |

## Limitations

- This is a discipline, not a hook; nothing enforces it mechanically.
- It is mirrored into `docs/OPERATIONS.md` and the console handoff snapshot
  so a fresh console carries it.
