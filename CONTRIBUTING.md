# Contributing to keyring-event-bus

## Local setup

The checkout runs where it sits: every path resolves from the checkout root
(`KEYRING_BUS_ROOT`), and runtime state goes under `state/` and `logs/`, which
`.gitignore` excludes. See [`README.md`](README.md) for Redpanda and Discord
bot setup.

Tools and packages the checks need. A missing blocking linter fails
`scripts/lint.sh`; a missing advisory one prints `SKIP`.

| Tool | Used for | Install |
| ---- | -------- | ------- |
| `python3` (3.10+) | runtime, tests | system |
| `websockets` (Python package) | `scripts/discord_bridge.py`, imported by `tests/test_thread_ingest.py` | `pip install websockets` |
| `jq` | runtime scripts, hooks and the shell tests | `brew install jq` / `apt-get install jq` |
| `ruff` | Python lint (blocking) | `pip install ruff` |
| `shellcheck` | shell lint (blocking) | `brew install shellcheck` |
| `gitleaks` | secret scan over history (blocking) | `brew install gitleaks` |
| `markdownlint-cli2` | markdown lint on changed files (advisory) | `npm i -g markdownlint-cli2` |
| `mypy` | type check of `scripts/` (advisory) | `pip install mypy` |
| `rpk` | broker e2e tests, skipped when the broker is down | Redpanda |

## Checks

```bash
tests/run.sh       # everything that needs no broker, lint included
scripts/lint.sh    # static checks only
```

This repo runs no GitHub Actions. `tests/run.sh` is the gate: run it on the
branch before opening a PR and paste the output into the PR's verification
comment. Lint configuration lives in `ruff.toml`, `.shellcheckrc`,
`.markdownlint.yaml`, `.gitleaks.toml` and `mypy.ini`; fix findings at the
root rather than disabling a rule, and give a reason in the PR when a disable
is unavoidable.

## Adding or changing a hook

1. Put the hook under `hooks/<role>/<name>/` with an executable `impl.sh` and a
   `spec.md`. Follow the runtime contract in
   [`hooks/README.md`](hooks/README.md).
2. Register it in `hooks/manifest.json` (schema: `hooks/manifest.schema.json`).
3. Add it to [`docs/hook/INDEX.md`](docs/hook/INDEX.md) under its role.
4. Run `scripts/check_manifest.py`; it fails when the manifest, the files on
   disk and the index disagree.

## Adding or changing a skill

Each skill is `skills/<name>/SKILL.md`, and its frontmatter `name` must match
the directory name (`scripts/check_manifest.py` checks this).

## Commit and PR conventions

- Work from an issue; branch `issue-<N>-<type>-<desc>` from a fresh
  `origin/main`.
- One concern per issue and per PR.
- Commit format: `type(scope): description` (Conventional Commits), English,
  title at most 50 characters, lowercase, no trailing period.
- PR titles in English. Link the issue with `Closes #N` for full scope or
  `Refs #N` for partial scope.
- Never commit directly to `main` and never force-push. `main` is protected
  against deletion and non-fast-forward pushes, accepts squash merges only,
  and deletes the head branch after merge.
