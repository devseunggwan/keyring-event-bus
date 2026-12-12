#!/usr/bin/env bash
# Static checks for this repo. No GitHub Actions run here, so this script is
# the gate: run it (through tests/run.sh) before opening a PR and paste the
# output into the PR's verification comment.
#
# Blocking: ruff, shellcheck, gitleaks.
# Advisory (print, never fail): markdownlint on changed files, mypy.
# A missing tool is reported as SKIP with its install hint, not as a pass.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

fail=0
skip() { echo "SKIP $1 (not installed; $2)"; }

echo "== ruff"
if command -v ruff >/dev/null 2>&1; then
  ruff check . || fail=1
else
  skip ruff "pip install ruff"
fi

echo "== shellcheck"
if command -v shellcheck >/dev/null 2>&1; then
  runtime=()
  tests=()
  while IFS= read -r f; do
    case "$f" in
      tests/*) tests+=("$f") ;;
      *) runtime+=("$f") ;;
    esac
  done < <(git ls-files -- '*.sh')
  if [[ ${#runtime[@]} -gt 0 ]]; then
    shellcheck --severity=warning "${runtime[@]}" || fail=1
  fi
  if [[ ${#tests[@]} -gt 0 ]]; then
    shellcheck --severity=warning --exclude=SC2154,SC2034 "${tests[@]}" || fail=1
  fi
else
  skip shellcheck "brew install shellcheck"
fi

echo "== gitleaks"
if command -v gitleaks >/dev/null 2>&1; then
  gitleaks git --no-banner --redact . || fail=1
else
  skip gitleaks "brew install gitleaks"
fi

echo "== markdownlint (advisory, files changed against origin/main)"
if command -v markdownlint-cli2 >/dev/null 2>&1; then
  base=""
  if git rev-parse --verify --quiet origin/main >/dev/null; then
    base="$(git merge-base HEAD origin/main 2>/dev/null || true)"
  fi
  md=()
  if [[ -n "$base" ]]; then
    while IFS= read -r f; do
      [[ -n "$f" ]] && md+=("$f")
    done < <(git diff --name-only --diff-filter=d "$base" -- '*.md')
  else
    echo "NOTE: origin/main unavailable; linting all tracked markdown"
    while IFS= read -r f; do
      [[ -n "$f" ]] && md+=("$f")
    done < <(git ls-files -- '*.md')
  fi
  if [[ ${#md[@]} -eq 0 ]]; then
    echo "no changed markdown files"
  elif ! markdownlint-cli2 "${md[@]}"; then
    echo "WARNING: markdownlint findings above are advisory" >&2
  fi
else
  skip markdownlint "npm i -g markdownlint-cli2"
fi

echo "== mypy (advisory)"
if python3 -m mypy --version >/dev/null 2>&1; then
  python3 -m mypy || echo "WARNING: mypy findings above are advisory" >&2
elif command -v mypy >/dev/null 2>&1; then
  mypy || echo "WARNING: mypy findings above are advisory" >&2
else
  skip mypy "pip install mypy"
fi

if [[ "$fail" -ne 0 ]]; then
  echo "LINT FAILED"
  exit 1
fi
echo "LINT OK"
