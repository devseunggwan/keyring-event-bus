# Hook runtime contract

Each hook under `hooks/<role>/<name>/impl.sh` is a short polling script. The
host runtime calls it on `poll_interval_secs` and turns its output into a wake
for the console chat.

The impl sources `$KEYRING_HOOK_RUNTIME` when that file exists. The runtime
provides three functions:

| Function | Meaning |
| --- | --- |
| `silent "<reason>"` | Nothing to report; exit quietly. |
| `log "<title>" "<json>"` | Append a line to the hook log. |
| `wake "<title>" "<json>"` | Wake the console with this payload. |

When `KEYRING_HOOK_RUNTIME` is unset (a bare checkout), the impl falls back to
printing the payload as JSON on stdout and the reason on stderr, so the script
can be dry-run by hand:

```bash
KEYRING_BUS_ROOT="$PWD" KEYRING_HOOK_STATE=/tmp/hookstate ./hooks/routing/dispatch-watch/impl.sh
```

State that must survive restarts (offsets, seen counts) lives under
`$KEYRING_HOOK_STATE` (default `~/.config/keyring/hook-state`). The repo never
writes into the checkout from a hook.
