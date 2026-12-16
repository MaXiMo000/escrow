# Changelog

## 0.7.0 - 2026-12-16

Upgrading `escrow serve`: pings are POST only, with the token in an
`Authorization: Bearer` header. A GET ping now answers 405. A POSTed ping
with `?token=` in its URL is still recorded, with a warning in the reply and
the log, and will be refused in a later release. `escrow ping --url` and
`escrow run --url` already send the header.

- `escrow serve` no longer loses an alert the webhook refuses: alerts wait in
  an outbox beside the state file (`state.alerts.json` for `state.json`) and
  are retried, oldest first, from 30 seconds doubling to 5 minutes, until
  delivered, across restarts. A restart no longer repeats delivered alerts.
- `escrow serve` supervises its watcher: a check that raises is logged and
  retried, a dead watcher thread is restarted, and `/health` answers 503 with
  the reason when checks fail or stall or alerts can't be delivered.
- `escrow serve` reads the webhook URL from `ESCROW_WEBHOOK` and never prints
  it; logs and `/health` name only its host and the HTTP status. The token is
  also accepted as the password of HTTP Basic auth, so a browser can open the
  status page without the token in its URL.
- `escrow gha` counts every scheduled run that did not succeed (timed out,
  cancelled, failed to start, waiting for approval) as failing; skipped and
  still-running runs count as having run. `--json` includes `conclusion`.
- `escrow k8s` reads each CronJob's schedule in its `spec.timeZone`, so a run
  a daylight-saving change skips is not reported late.
- Pings lock the state file, so jobs pinging at the same moment no longer
  overwrite each other.
- The longest gap of a schedule is worked out a day at a time: `* * * * *`
  takes milliseconds instead of seconds.
- `escrow --version`.
- A project page in `site/`, and a README that leads with `escrow gha --org`
  and the GitHub Action.

## 0.6.0 - 2026-11-18

- `escrow serve` has a status page at `/`: every job, worst first, refreshing once a minute, token-gated, no scripts.
- A container image for `escrow serve` (non-root, state on a volume, health check), published to `ghcr.io/maximo000/escrow` on release.

## 0.5.0 - 2026-11-18

- `schedule:` for pinged jobs: a five-field cron line, with `grace` (default 1h) and `timezone` (default UTC). A job is overdue when its latest scheduled run plus the grace passes without a ping.

## 0.4.1 - 2026-10-16

- Documentation: a demo of real output at the top of the README, a security policy, a changelog, and issue templates.

## 0.4.0 - 2026-10-02

- `escrow gha --org` scans every repository of an organization or user.
- `escrow k8s` checks Kubernetes CronJobs.
- A GitHub Action.

## 0.3.0 - 2026-09-27

- `escrow gha`: find scheduled GitHub Actions workflows that stopped running, including ones GitHub disabled.

## 0.2.0 - 2026-09-26

- `escrow serve` accepts pings over HTTP and alerts a webhook on changes.
- `escrow run` records failures as well as runs.
- CI on Windows.

## 0.1.0 - 2026-09-10

- First release: declare jobs and intervals, ping, and check for silence.
