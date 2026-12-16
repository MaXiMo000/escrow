# Security

## Reporting a problem

Report vulnerabilities privately through GitHub: **Security -> Report a
vulnerability** on this repository. Please do not open a public issue for
anything exploitable. You will get an acknowledgement within 72 hours.

## What escrow handles

- **Local state only by default.** `escrow ping`, `run` and `check` read and
  write a JSON state file; nothing leaves the machine.
- **`escrow serve` binds to 127.0.0.1 by default** and refuses to listen
  beyond it without a token. The token is compared in constant time and read
  from a header only: pings are POST requests with `Authorization: Bearer`,
  so a link preview or prefetch cannot record one.
- **Secrets come from the environment** (`ESCROW_TOKEN`, `ESCROW_WEBHOOK`,
  `GITHUB_TOKEN` / `GH_TOKEN`) and never from `escrow.yaml`. Prefer them to
  `--token` and `--webhook`: command lines are visible to other local users
  and in CI logs. escrow never prints the token or the webhook URL; logs and
  `/health` name only the webhook's host and the HTTP status it returned.
- `escrow gha` and `escrow k8s` only read: they list workflow runs and
  CronJobs, and never change them.

## Supply chain

- GitHub Actions are pinned to full commit SHAs.
- Releases publish to PyPI through trusted publishing (OIDC); no long-lived
  token is stored in the repository.
