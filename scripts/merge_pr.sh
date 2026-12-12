#!/usr/bin/env bash
# merge_pr.sh <PR번호> — 디스코드 스레드 승인 없이는 머지하지 않는다.
# 승인 게이트(approval_gate.py)를 통과해야만 GitHub 머지 API 를 부른다.
set -euo pipefail
PR="${1:?PR 번호가 필요합니다}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! python3 "$HERE/approval_gate.py" check merge "PR-$PR"; then
  echo "머지 차단: 디스코드 스레드 승인이 없습니다. q-keyring 스레드의 답을 기다립니다." >&2
  exit 2
fi
REPO_DIR="${KEYRING_REPO_DIR:-$HOME/workspace/pr-result-parent-channel}"
TOKEN="$(git -C "$REPO_DIR" remote get-url origin | sed -E 's|https://([^@]+)@.*|\1|' | cut -d: -f2)"
METHOD="${MERGE_METHOD:-squash}"
RESULT="$(curl -s -X PUT -H "Authorization: token $TOKEN" -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/devseunggwan/keyring-event-bus/pulls/$PR/merge" \
  -d "{\"merge_method\":\"$METHOD\"}" | python3 -c "
import json,sys
d=json.load(sys.stdin)
print('merged:', d.get('merged'), '| sha:', (d.get('sha') or '')[:8], '| msg:', d.get('message') or '')
")"
echo "$RESULT"
# 실행 원장: 승인된 머지가 실제로 됐음을 DB 에 남긴다(안 남기면 '승인됐는데 실행 안 됨'으로 보인다).
case "$RESULT" in
  merged:\ True*) python3 "$HERE/approval_gate.py" done merge "PR-$PR" --result "$RESULT" >/dev/null || true ;;
esac
