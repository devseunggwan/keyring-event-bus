# Hook Index

Hooks grouped by role. The canonical registry is
[`hooks/manifest.json`](../../hooks/manifest.json); the runtime contract is
[`hooks/README.md`](../../hooks/README.md).

## routing

Move work forward: turn new tasks into dispatches and surface new decisions.

| Hook | Trigger | Spec |
|------|---------|------|
| dispatch-watch | poll 10s | [spec](../../hooks/routing/dispatch-watch/spec.md) |
| decision-watch | poll 10s | [spec](../../hooks/routing/decision-watch/spec.md) |

## recovery

Bring finished work back to the console so nothing is left hanging.

| Hook | Trigger | Spec |
|------|---------|------|
| results-watch | poll 15s | [spec](../../hooks/recovery/results-watch/spec.md) |
| empty-session-watch | poll 90s | [spec](../../hooks/recovery/empty-session-watch/spec.md) |

## audit

Catch cases where a decision was needed but no question was posted, and where a
verified dispatch never produced a result.

| Hook | Trigger | Spec |
|------|---------|------|
| missing-question-watch | poll 60s | [spec](../../hooks/audit/missing-question-watch/spec.md) |
| missing-result-watch | poll 60s | [spec](../../hooks/audit/missing-result-watch/spec.md) |
