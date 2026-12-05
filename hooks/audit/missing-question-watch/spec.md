# missing-question-watch

Role: `audit` · Trigger: poll every 60s

Runs `scripts/audit_missing_questions.py` on every poll, then wakes the console
when `state/missing_questions.jsonl` has new lines. A line means a result asked
the user for a decision (or an assumption the user must confirm) but no
decision request reached Discord.

It detects only; it never posts a thread by itself, because a result carries no
question body or options.

State: `$KEYRING_HOOK_STATE/missing_questions.seen`.

Silent when: no violations file, no new violation.
