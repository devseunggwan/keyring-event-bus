# empty-session-watch

Role: `recovery` · Trigger: poll every 90s

Runs `scripts/empty_session_scan.py`, which reconstructs each side chat's life
from `orchestration.chat_events` (per partition offset) and flags a chat that
has a `created` event but no `dispatched` event within the grace window
(default 180s) — i.e. a chat was created but the brief never arrived. Chats
that later got `closed`/`abandoned`, chats already in `state/dispatched.jsonl`
(pre-bus legacy rows), and test-prefix tasks are excluded.

The hook wakes the console only when new candidate lines appear in
`state/empty_sessions.jsonl` (a seen counter tracks the last handled count).
It never deletes anything: only the console has the chat tools, and it
confirms then `chat_delete`s + emits `chat-abandoned`.

State: `$KEYRING_HOOK_STATE/empty_sessions.seen` (last handled line count).

Silent when: no empty-session log, no new candidate line, or the log is
unreadable.
