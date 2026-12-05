#!/usr/bin/env bash
# Run every check that needs no broker: manifest/skill invariants, shell
# syntax, python compile, and root-path resolution.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

fail=0

echo "== manifest"
python3 scripts/check_manifest.py || fail=1

echo "== shell syntax"
while IFS= read -r f; do
  bash -n "$f" || { echo "syntax: $f"; fail=1; }
done < <(find scripts hooks tests -type f -name '*.sh')

echo "== python compile"
python3 -m py_compile scripts/*.py || fail=1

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
PY

if [[ "$fail" -ne 0 ]]; then
  echo "FAILED"
  exit 1
fi
echo "ALL OK"
