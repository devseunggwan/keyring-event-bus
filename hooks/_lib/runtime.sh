#!/usr/bin/env bash
# Shared runtime shim for hook impls.
#
# The host runtime exports KEYRING_HOOK_RUNTIME pointing at a file that defines
# silent/log/wake. A bare checkout has no such file, so define the three
# functions here instead: silent prints the reason to stderr and exits 0, log
# echoes a log line to stderr, wake prints the payload JSON to stdout. That
# makes every impl runnable by hand for verification.
set -euo pipefail

if [[ -n "${KEYRING_HOOK_RUNTIME:-}" && -f "${KEYRING_HOOK_RUNTIME}" ]]; then
  # shellcheck source=/dev/null
  source "$KEYRING_HOOK_RUNTIME"
else
  silent() { printf 'silent: %s\n' "${1:-}" >&2; exit 0; }
  log() { printf 'log: %s %s\n' "${1:-}" "${2:-}" >&2; }
  wake() { printf '%s\n' "${2:-{\}}"; exit 0; }
fi

: "${KEYRING_BUS_ROOT:=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
: "${KEYRING_HOOK_STATE:=$HOME/.config/keyring/hook-state}"
mkdir -p "$KEYRING_HOOK_STATE"
export KEYRING_BUS_ROOT
