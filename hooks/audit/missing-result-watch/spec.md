# missing-result-watch

Role: `audit` · Trigger: poll every 60s

Runs `scripts/missing_result_scan.py` on every poll, then wakes the console when
`state/missing_results.jsonl` has a new line that is still an open candidate in
`state/missing_results.json`.

A line means a task was **dispatched with `verified: true`** and has not been
closed/cancelled, yet no result for its `task_id` reached `orchestration.results`
within the grace window (default 600s). This catches the 2026-12-06 incident
(`req-1578908341478891674`): a verified dispatch whose result was never
published, so the Discord thread reply was silently missing. `missing-question-watch`
catches a result that asks for a decision; this hook catches a result that never
arrived at all.

## Verdict rules

A dispatched record is flagged only when **all** hold:

1. `verified: true`
2. `status` is not `closed` / `cancelled` / `canceled`
3. `task_id` is not a test prefix (`test-`/`e2e-`/`audit-`/`verify-`/`smoke-`/`live-`/`probe`)
4. `chat_id` is not a placeholder (empty, or starts with `(` such as `(handled-in-console)`)
5. no result with that `task_id` exists in `orchestration.results`
6. no `task_id` entry exists in `orchestration.decision_requests` (a decision
   waiting for the user is expected, not a missing result)
7. more than `MISSING_RESULT_GRACE_SECS` (default 600s) have passed since
   `dispatched_at`, but not more than `MISSING_RESULT_MAX_AGE_SECS` (default
   24h) — older dispatches are skipped so a first run does not flood the
   console with stale, never-cleaned records.

## Detection only

It never re-publishes a result: the result body is unknown. The console reads the
candidate and tells the owning work chat to publish its result.

## Cost

The results topic is followed by per-partition offset pointers, so each poll
reads only new records. Result `task_id`s and decision `task_id`s are kept in a
persistent set (`state/missing_result_seen.json`) so a rotation or re-read does
not re-judge them. Each task is logged to `state/missing_results.jsonl` at most
once.

State: `$KEYRING_HOOK_STATE/missing_results.seen` (line cursor),
`state/missing_result_seen.json`, `state/missing_result.{results,decisions}.offsets.json`.

Silent when: no violations file, no new line, or every new line is already
resolved (its task has since published a result).
