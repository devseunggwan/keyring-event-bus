# missing-result-watch

Role: `audit` · Trigger: poll every 60s

Runs `scripts/missing_result_scan.py` on every poll, then wakes the console when
`state/missing_results.jsonl` has a new line that is still an open candidate in
`state/missing_results.json`.

A line means a task was **dispatched with `verified: true`** and has no result for
its `task_id` in `orchestration.results`, and the owning chat is no longer running
(or its liveness cannot be confirmed). This catches the 2026-12-06 incident
(`req-1578908341478891674`): a verified dispatch whose result was never published,
so the Discord thread reply was silently missing. `missing-question-watch` catches
a result that asks for a decision; this hook catches a result that never arrived
at all.

## Why liveness (2026-12-06 false-positive fix)

The first version used only a 600s grace window and flagged a task that was still
being worked on (`req-1578951013799305370-followup-...`, 11 minutes in, chat still
`running_work: true`). PR-create + test + deploy work legitimately takes 10–20+
minutes. So the grace is now 45 minutes **and** the owning chat's liveness decides
the verdict: a live chat is not a missing result.

## Verdict rules

A dispatched record is a candidate only when **all** hold:

1. `verified: true`
2. `status` is not `closed` / `cancelled` / `canceled`
3. `task_id` is not a test prefix (`test-`/`e2e-`/`audit-`/`verify-`/`smoke-`/`live-`/`probe`)
4. `chat_id` is not a placeholder (empty, or starts with `(` such as `(handled-in-console)`)
5. no result with that `task_id` exists in `orchestration.results`
6. no `task_id` entry exists in `orchestration.decision_requests` (a decision
   waiting for the user is expected, not a missing result)
7. not older than `MISSING_RESULT_MAX_AGE_SECS` (default 24h) since `dispatched_at`

Then **liveness** decides the reason:

- **`closed`/`abandoned` recorded** for the chat (in `orchestration.chat_events` or
  `state/chat_closed.jsonl`) → the chat finished but no result was published →
  flagged, `reason = "no-result-after-close"`.
- **No close record and within the grace window** (`MISSING_RESULT_GRACE_SECS`,
  default 2700s = 45 min) → likely still working → **excluded** (in progress).
- **No close record and past the grace window** → liveness cannot be confirmed →
  flagged, `reason = "unknown-liveness"` (the console checks whether the chat is
  still alive before acting).

## Re-alert throttle

The same `task_id` is not re-alerted on every poll. `state/missing_results.seen`
holds the last alert time per `task_id`, and a new log line (which wakes the
console) is written at most once per `MISSING_RESULT_REALERT_SECS` (default
1800s = 30 min). The snapshot `state/missing_results.json` always lists every
current candidate regardless of the throttle.

## Detection only

It never re-publishes a result: the result body is unknown. The console reads the
candidate and tells the owning work chat to publish its result.

## Cost

The results and chat_events topics are followed by per-partition offset pointers,
so each poll reads only new records. Result `task_id`s and decision `task_id`s are
kept in a persistent set (`state/missing_result_seen.json`) so a rotation or
re-read does not re-judge them.

State: `$KEYRING_HOOK_STATE/missing_results.seen` (line cursor),
`state/missing_results.seen` (per-task alert throttle),
`state/missing_result_seen.json`, `state/missing_result.{results,decisions,chat_events}.offsets.json`.

Silent when: no violations file, no new line, or every new line is already
resolved (its task has since published a result) or throttled.
