# dispatch-watch

Role: `routing` · Trigger: poll every 10s

Runs `scripts/pipeline.sh` (tasks → triage → dispatch), then delegates the
verdict to `scripts/dispatch_watch.py`, which follows `orchestration.dispatch`
and wakes the console for every record with `state=queued` whose `task_id` is
not yet in `state/dispatched.jsonl`.

**Read / pending / processed separation (fixed 2026-12-05):**
- The **read position** (`orchestrator_dispatch.read.json`) advances with what
  was read, independent of processing. So one stuck task at offset 0 does not
  hide a later task at offset 500 — the later one is still read and surfaced.
- The **pending set** (`orchestrator_dispatch.pending.json`) is the durable list
  of queued events not yet recorded in `dispatched.jsonl`. A task leaves it when
  it is dispatched (recorded) or is a test prefix.
- The **processed pointer** (`orchestrator_dispatch.processed.json`) is the
  display value: per partition, the lowest pending offset (or the read position
  when nothing is pending).

**No re-wake after rotation**: `dispatched.jsonl` is rotated to `.1`, and the
watcher reads both files, so an already-dispatched task is not woken again.

Re-alert throttle: while a task waits normally it is re-woken at most every
`DISPATCH_REWAKE_SECS` (120s). After `DISPATCH_FAILURE_GRACE_SECS` (300s) with
no dispatch it is flagged in `dispatch_failures` and re-woken only every
`DISPATCH_FAILURE_REWAKE_SECS` (900s). Pending entries are pruned by age
(`DISPATCH_PENDING_MAX_AGE_SECS`, 7 days by default), never by a size cap.
Because the read position has already advanced past an event, an **expired**
pending entry is not silently dropped: it is moved to a durable failed queue
(`orchestrator_dispatch.failed.json`) and reported in that poll's
`dispatch_failures`, so unresolved work stays visible rather than vanishing.

Test prefixes (`e2e-`, `test-`, `audit-`, `verify`, `smoke`, `live-`, `probe`)
are skipped and never enter the pending set. `req-` is the real request prefix
and is never treated as a test.

Silent when: Redpanda unreachable, nothing pending, or pending dispatches are
within the re-alert interval.
