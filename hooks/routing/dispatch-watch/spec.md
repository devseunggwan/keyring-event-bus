# dispatch-watch

Role: `routing` · Trigger: poll every 10s

Runs `scripts/pipeline.sh` (tasks → triage → dispatch), then delegates the
verdict to `scripts/dispatch_watch.py`, which follows `orchestration.dispatch`
per partition offset and wakes the console for every record with
`state=queued` whose `task_id` is not yet in `state/dispatched.jsonl`.

**Pointer separation (fixed 2026-12-05):** the wake is not treated as the
completion. The processed pointer (`orchestrator_dispatch.processed.json`) only
advances to the contiguous point where a `task_id` is actually recorded in
`dispatched.jsonl` (or the record is a test prefix). A dispatch that was
announced but never recorded is re-read and re-woken on the next poll, so no
queued task is silently lost. Idempotency stays in `dispatched.jsonl`.

Re-alert throttle: while a task waits normally it is re-woken at most every
`DISPATCH_REWAKE_SECS` (120s). After `DISPATCH_FAILURE_GRACE_SECS` (300s) with
no dispatch it is flagged in `dispatch_failures` and re-woken only every
`DISPATCH_FAILURE_REWAKE_SECS` (900s).

Test prefixes (`e2e-`, `test-`, `audit-`, `verify`, `smoke`, `live-`, `probe`)
are skipped and advance the pointer like a dispatch. `req-` is the real request
prefix and is never treated as a test.

State: `$KEYRING_HOOK_STATE/orchestrator_dispatch.processed.json` (partition →
next offset, advances only on confirmed dispatch),
`orchestrator_dispatch.retries.json` (re-alert bookkeeping).

Silent when: Redpanda unreachable, no new record, all queued tasks already
dispatched, or pending dispatches are within the re-alert interval.
