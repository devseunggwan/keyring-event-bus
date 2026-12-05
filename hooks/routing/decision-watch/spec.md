# decision-watch

Role: `routing` · Trigger: poll every 10s

Follows `orchestration.decisions` per partition offset. Each new decision
record wakes the console with `{partition, offset, value}`. The per-partition
pointer is required: a summed high watermark misses a record that lands later
on another partition.

State: `$KEYRING_HOOK_STATE/decisions.parts.json`.

Silent when: Redpanda unreachable, no new decision.
