#!/usr/bin/env bash
# Run every check that needs no broker: manifest/skill invariants, static
# lint (scripts/lint.sh), shell syntax, python compile, and root-path resolution.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

fail=0

echo "== manifest"
python3 scripts/check_manifest.py || fail=1

echo "== lint"
bash scripts/lint.sh || fail=1

echo "== shell syntax"
while IFS= read -r f; do
  bash -n "$f" || { echo "syntax: $f"; fail=1; }
done < <(find scripts hooks tests -type f -name '*.sh')

echo "== python compile"
python3 -m py_compile scripts/*.py || fail=1

echo "== decision lifecycle (pure, no broker)"
python3 tests/decision_lifecycle_test.py || fail=1

echo "== persona brief render (pure, no broker)"
python3 tests/persona_brief_test.py || fail=1

echo "== missing_result_scan regression (file inputs, no broker)"
bash tests/missing_result_scan_test.sh || fail=1

echo "== chat_reaper regression (file inputs, no broker)"
python3 tests/chat_reaper_test.py || fail=1

echo "== status_vocab shared vocabulary (pure, no broker)"
python3 tests/status_vocab_test.py || fail=1

echo "== vocab system values English + display Korean (pure, no broker)"
python3 tests/vocab_test.py || fail=1

echo "== triage lane judgement (pure, no broker)"
python3 tests/triage_lane_test.py || fail=1

echo "== audit_missing_questions request-judgement regression (pure, no broker)"
python3 tests/audit_missing_questions_test.py || fail=1

echo "== button + consume resilience (pure, no broker)"
python3 tests/button_and_consume_test.py || fail=1

echo "== record_dispatch status-on-dispatch + detection alive (no broker)"
bash tests/record_dispatch_status_test.sh || fail=1

echo "== approval gate (미승인 차단·디스코드 답 승인, no broker)"
python3 tests/approval_gate_test.py || fail=1
python3 tests/approval_ledger_test.py || fail=1

echo "== state_db (WAL·DB lock·멱등·마이그레이션, no broker)"
python3 tests/state_db_test.py || fail=1

echo "== result ledger (착지 순서·재시도·멱등·오프셋, no broker)"
python3 tests/result_ledger_test.py || fail=1

echo "== path resolution"
KEYRING_BUS_ROOT="$ROOT" python3 - <<'PY' || fail=1
import importlib.util, os
root = os.environ["KEYRING_BUS_ROOT"]
spec = importlib.util.spec_from_file_location(
    "dispatcher", os.path.join(root, "scripts", "dispatcher.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
assert mod.ROOT == root, mod.ROOT
assert mod.QUEUE.endswith("state/dispatch.queue.jsonl"), mod.QUEUE
print("root:", mod.ROOT)

# dispatch_watch.py resolves to the same checkout and reads the processed pointer
# from KEYRING_HOOK_STATE (not the checkout).
spec = importlib.util.spec_from_file_location(
    "dispatch_watch", os.path.join(root, "scripts", "dispatch_watch.py"))
dw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dw)
assert dw.ROOT == root, dw.ROOT
assert dw.CONSUME_NEW.endswith("scripts/consume_new.py"), dw.CONSUME_NEW
print("dispatch_watch root:", dw.ROOT)
PY

echo "== thread ingest (no broker)"
python3 tests/test_thread_ingest.py || fail=1

echo "== decision result reply (no broker)"
KEYRING_BUS_ROOT="$ROOT" python3 tests/decision_result_reply_test.py || fail=1

echo "== result thread name = request topic (pure, no broker)"
python3 tests/result_thread_name_test.py || fail=1

echo "== result embed format (pure, no broker)"
python3 tests/result_embed_format_test.py || fail=1

echo "== result delivery robustness (pure, no broker)"
python3 tests/result_delivery_robustness_test.py || fail=1

echo "== thread fallback + UX K/G (pure, no broker)"
python3 tests/thread_fallback_and_ux_kg_test.py || fail=1

echo "== cleaned question threads re-close (pure, no broker)"
python3 tests/thread_reclose_test.py || fail=1

echo "== publish-result idempotency guard (pure, no broker)"
python3 tests/publish_result_idempotency_test.py || fail=1

echo "== dispatch_watch e2e (skipped if broker down)"
# Use the same broker for the health gate and the e2e test (#19).
export RPK_BROKERS="${RPK_BROKERS:-127.0.0.1:9092}"
if timeout 5 rpk cluster health 2>/dev/null | grep -q "Healthy:.*true"; then
  bash tests/dispatch_watch_e2e.sh || fail=1
else
  echo "broker down — skipping e2e"
fi

echo "== cron_task e2e (dry-run always; live publish if broker up)"
bash tests/cron_task_e2e.sh || fail=1

echo "== deploy health poll (no broker)"
bash tests/deploy_health_poll_test.sh || fail=1

if [[ "$fail" -ne 0 ]]; then
  echo "FAILED"
  exit 1
fi
echo "ALL OK"
