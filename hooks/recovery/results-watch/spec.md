# results-watch

Role: `recovery` · Trigger: poll every 15s

Follows `orchestration.results` per partition offset and wakes the console with
each new result whose `task_id` is not already closed
(`state/dispatched.jsonl` rows with `status=closed`). This is what keeps a
finished task from being lost and its work chat from staying alive.

State: `$KEYRING_HOOK_STATE/orchestration_results.parts.json`.

Silent when: Redpanda unreachable, no new result, every result already closed.
