# keyring-event-bus

An event-bus orchestration harness on a single local Redpanda node. Work
requests land on a topic, get a lane from triage, are dispatched to side chats,
and come back as results — and every step that needs the user's decision goes
out to Discord instead of being asked in a chat.

## Layout

```text
scripts/          runtime scripts (pipeline, dispatch, router, bridge, recovery)
hooks/            polling hooks: manifest.json + <role>/<name>/{impl.sh,spec.md}
skills/           SKILL.md specs for the recurring workflows
conf/             redpanda.yaml
docs/             operations, workflow-bus design, hook index
tests/            checks that run without a broker
```

`bin/` is gone. Every path resolves from the checkout root (`KEYRING_BUS_ROOT`),
so a clone runs where it sits; state and logs go under the checkout's `state/`
and `logs/`, which `.gitignore` excludes.

## Topics

| Topic | Key | Written by |
| --- | --- | --- |
| `orchestration.tasks` | task_id | bridge, console |
| `orchestration.triage` | task_id | `scripts/triage.sh` |
| `orchestration.dispatch` | task_id | `scripts/dispatcher.py` |
| `orchestration.chat_events` | task_id | console |
| `orchestration.decision_requests` | request_id | dispatcher, console, work chats |
| `orchestration.decisions` | task_id | `scripts/discord_bridge.py` |
| `orchestration.results` | task_id | work chats |

Design: [`docs/workflow_bus_design.md`](docs/workflow_bus_design.md).

## Setup

1. Install Redpanda, then adjust the paths in `conf/redpanda.yaml` if your
   `$HOME` differs from the one it was written for. (Or let
   `scripts/ensure-redpanda.sh` fetch and wire it from a vendored `.deb`.)
2. Copy `.env.example` to `~/.config/keyring/discord_bot.env`, fill the bot
   token, guild and user id, and `chmod 600`.
3. Run `scripts/start-all.sh`.
4. Register the four hooks from `hooks/manifest.json` in your host runtime with
   delivery pointed at the console chat.

## Deploy

`main` is the source of truth. Deploy it to the operating tree with:

```bash
scripts/deploy.sh            # sync main → operating tree, restart, health-check, auto-rollback
scripts/deploy.sh --check    # show what would deploy (no writes)
scripts/deploy.sh --rollback # restore the last snapshot and restart
```

See `docs/DEPLOY.md` for rollback and manual recovery.

## Checks

```bash
scripts/check_manifest.py     # manifest/schema/skills/hook invariants
scripts/lint.sh               # ruff, shellcheck, gitleaks (+ advisory markdownlint, mypy)
tests/run.sh                  # manifest check + lint + shell syntax + python compile
```

No GitHub Actions run on this repo; `tests/run.sh` is the gate before a PR
(see `CONTRIBUTING.md`).

`scripts/cron_task.py` lets a scheduled job put a task on the bus instead of
waking the console directly (`router.sh cron-task`). Do **not** use it for the
infrastructure recovery cron — if the bus is down, a bus task has no processor.
See `docs/OPERATIONS.md` (cron → bus glue) and `docs/cron-task-example.md`.

## Security

- The bot token is read from a file outside the checkout and never appears in
  the repo or the logs. It is visible in process arguments while some commands
  run; see `SECURITY.md`.
- `state/`, `logs/`, `redpanda-data/`, `redpanda-coredump/`, `lib/` and `*.env`
  are runtime artifacts and secrets, excluded by `.gitignore`.

## License

MIT
