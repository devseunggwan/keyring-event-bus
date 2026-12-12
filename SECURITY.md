# Security Policy

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Report via GitHub Security Advisory:
**[devseunggwan/keyring-event-bus/security/advisories/new](https://github.com/devseunggwan/keyring-event-bus/security/advisories/new)**

Include:

- Description of the vulnerability and its impact
- Steps to reproduce
- Any suggested fix (optional)

### Disclosure Timeline

| Severity | Target response | Public disclosure |
| -------- | --------------- | ----------------- |
| Critical | 48 hours | After patch is released |
| High | 7 days | 30 days after report |
| Medium / Low | 30 days | 90 days after report |

Expedited disclosure is available for actively exploited vulnerabilities.

## Supported Versions

Only the latest version on the `main` branch receives security patches.

## Secret Handling

- The Discord bot token is read from a file outside the checkout
  (`.env.example` shows the expected shape with placeholder values) and never
  appears in the repo or the logs.
- It does appear in process arguments while some commands run:
  `scripts/start-bridge.sh` passes it to `systemd-run --setenv`, and the
  bridge and `scripts/post_daily.py` pass it to `curl` as an
  `Authorization` header argument. Other local users can read it from the
  process list during those calls, so run the bus on a single-user host.
- `state/`, `logs/`, `redpanda-data/`, `redpanda-coredump/`, `lib/` and `*.env`
  are runtime artifacts and secrets, excluded by `.gitignore`.
- `scripts/lint.sh` runs `gitleaks git` over the full history, and GitHub
  secret scanning with push protection is enabled on the repository.
