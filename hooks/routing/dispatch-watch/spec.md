# dispatch-watch

Role: `routing` · Trigger: poll every 10s

Runs `scripts/pipeline.sh` (tasks → triage → dispatch), then follows
`orchestration.dispatch` per partition offset. Every record with
`state=queued` whose `task_id` is not yet in `state/dispatched.jsonl` becomes a
wake for the console, which creates the side chat.

State: `$KEYRING_HOOK_STATE/orchestrator_dispatch.parts.json` (partition →
offset).

Silent when: Redpanda unreachable, no new record, all queued tasks already
dispatched.
