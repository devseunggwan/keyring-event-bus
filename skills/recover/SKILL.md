---
name: recover
description: >
  Bring the local Redpanda broker, the Discord bridge and the polling hooks back
  up after a VM replacement or a crash, and report which parts came up and which
  did not.
when_to_use: >
  Triggers on "복구", "recover", "다시 띄워", "VM 교체", "브리지 죽었".
  Do NOT activate on routine dispatch or decision work.
verified-against-runtime: true
runtime-verified-at: 2026-12-05
runtime-verified-note: "scripts/start-all.sh brought redpanda (rpk cluster health true) and discord_bridge.py up from a cold state; pipeline.sh reported triage N new task(s)."
---

# Recover

## Overview

The broker and bridge are long-running processes on a machine that gets
replaced. This skill is the single recovery entry point, so a fresh VM reaches
the same state with one command.

**Core principle:** one command restarts everything; it skips whatever is
already healthy.

## When to Use

- After a VM replacement or reboot.
- When `rpk cluster health` fails or the bridge process is gone.
- When a polling hook is disabled.

## Process

### Step 1: Check what is up

```bash
timeout 5 rpk cluster health            # expect Healthy: true
pgrep -f "scripts/discord_bridge.py"    # expect at least one pid
timeout 10 rpk topic list               # expect the 7 topics
```

Done when: you know which of broker / bridge / topics are down.

### Step 2: Restart

```bash
scripts/start-all.sh
```

It starts Redpanda only if unhealthy, and the bridge only if not running.

Done when: the script prints `redpanda: already healthy` or `healthy`, and
`discord bridge: started pid <n>` or `already running`.

### Step 3: Check the hooks

The four polling hooks (`dispatch-watch`, `decision-watch`, `results-watch`,
`missing-question-watch`) must be enabled. If one is off, report it and ask
the user before enabling — recovery does not silently turn hooks on.

Done when: each hook's enabled state is known.

### Step 4: Verify the pipeline

```bash
scripts/pipeline.sh    # expect "triage: N new task(s)"
```

Done when: the pipeline runs without error.

## Error Handling

| Error | Recovery |
|-------|----------|
| Token file missing (`~/.config/keyring/discord_bot.env`) | The bridge exits 3. Tell the user the file is missing; never print the token. |
| Redpanda starts but never healthy | Read `logs/redpanda.log` last error line and report it. |
| Topic list short | `scripts/start-all.sh` recreates missing topics on next pipeline run. |

## Limitations

- Hooks are enabled by the host runtime, not this repo; recovery only reports
  their state.
- The bridge needs `websockets` installed in the interpreter it runs under.
