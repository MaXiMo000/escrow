# escrow

[![ci](https://github.com/MaXiMo000/escrow/actions/workflows/ci.yml/badge.svg)](https://github.com/MaXiMo000/escrow/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/escrow-evidence)](https://pypi.org/project/escrow-evidence/)
[![Project page](https://img.shields.io/badge/project%20page-maximo000.github.io%2Fescrow-blue)](https://maximo000.github.io/escrow/)

**Finds the scheduled jobs that stopped running and told no one: GitHub
Actions schedules (including the ones GitHub switched off), Kubernetes
CronJobs, and your own cron jobs.**

```
$ pip install escrow-evidence
$ escrow gha --org pallets
[OK] pallets/flask: 'Lock inactive closed issues (lock.yaml)' ran on schedule 9h ago, within its 1d schedule
[XX] pallets/jinja: 'Lock inactive closed issues (lock.yaml)' ran on schedule 9h ago and failed
[XX] pallets/itsdangerous: 'Lock inactive closed issues (lock.yaml)' ran on schedule 8h ago and failed
[OK] pallets/click: 'Nightly tests (nightly.yaml)' ran on schedule 3h ago, within its 1d schedule
[--] pallets/pallets-sphinx-themes: 'Lock inactive closed issues (lock.yaml)' was disabled by GitHub after 60 days without repository activity -- its schedule no longer runs, and nothing said so
...
5/8 scheduled workflow(s) ok, 3 need attention
```

(Real output, 2026-12-16, trimmed: no config, and no change to any
workflow.)

A job that fails loudly gets noticed. One that silently *stops* -- a
schedule GitHub disabled after 60 quiet days, a CronJob whose every Job
fails, a cron entry lost in a deploy -- produces nothing: no error, no log
line, no exit code. "No alert" and "everything's fine" look the same to
anything that only watches for failure. escrow checks for the silence.

- [GitHub Actions schedules](#github-actions-schedules) -- `escrow gha`, nothing to set up
- [Every morning, as a GitHub Action](#every-morning-as-a-github-action) -- one issue, kept up to date
- [Kubernetes CronJobs](#kubernetes-cronjobs) -- `escrow k8s`, nothing to set up
- [Your own cron jobs](#your-own-cron-jobs) -- `escrow run` / `ping` / `check`
- [Across machines: `escrow serve`](#across-machines-escrow-serve) -- a small self-hosted receiver

The package is `escrow-evidence` (`escrow` was taken on PyPI); the command
it installs is `escrow`. Python 3.10 or newer, on Linux, macOS or Windows.

## GitHub Actions schedules

```bash
escrow gha OWNER/REPO [OWNER/REPO ...]
escrow gha --org ORG          # every live repository of an organization or user
```

A scheduled workflow goes quiet in ways that raise nothing: GitHub
**disables the schedule after 60 days without repository activity**,
scheduled runs fail or get dropped, a cron edit leaves one that never
fires. `escrow gha` reads each workflow's own `cron:` lines, works out the
longest gap they should ever leave (over two years, so monthly and yearly
schedules come out right), and compares it with the latest scheduled run
the Actions API has on record. Nothing to add to the workflow.

- **Disabled by GitHub** (`[--]`, needs attention): the 60-day auto-disable.
  A workflow someone disabled by hand is listed too, but not counted.
- **Overdue** (`[!!]`): no scheduled run within its longest gap plus
  `--grace` (default `1h`, for GitHub starting scheduled runs late). The
  filtered runs list can lag behind, so a workflow is only called overdue
  after an unfiltered query agrees.
- **Failed** (`[XX]`): the latest scheduled run ended any way but success --
  failed, timed out, failed to start, cancelled, or waiting for approval. A
  run GitHub skipped (the workflow's own `if:` chose to do nothing) or one
  still in progress counts as having run.
- **Never seen** (`[??]`): scheduled, with no scheduled run on record. A
  workflow added less than one schedule ago reads as waiting for its first
  run instead.

`--org` skips archived repositories and forks (schedules never run there)
and checks eight repositories at a time. `--json` prints every result,
with each run's `conclusion`. Set `GITHUB_TOKEN` (or `GH_TOKEN`) for private
repositories, or for more than a few repositories an hour; a repository
escrow could not read is reported as such, never as fine.

On 16 December 2026, 57 of the 100 most-starred repositories on GitHub ran
scheduled workflows, and 24 of those had at least one that needed attention:
45 workflows whose latest scheduled run had failed, been cancelled or failed
to start, 3 that had never run on schedule, and a weekly job last run on
schedule 51 days earlier. Run on one real account, it found two security
scans GitHub had disabled, and a weekly CI whose last two scheduled runs had
failed: Docker Hub had started refusing an image pull that only the
scheduled job made.

## Every morning, as a GitHub Action

The same check, run daily, keeping **one** issue (label `escrow`) listing
what needs attention, and closing it when everything runs again:

```yaml
# .github/workflows/escrow.yml
name: escrow
on:
  schedule:
    - cron: "23 6 * * *"
  workflow_dispatch: {}
permissions:
  actions: read
  contents: read
  issues: write
jobs:
  escrow:
    runs-on: ubuntu-latest
    steps:
      - uses: MaXiMo000/escrow@v0.6.0   # pin a tag or a commit SHA
        with:
          grace: 1h
          # org: my-org                 # every repository of an org needs a token that can read them:
          # token: ${{ secrets.ESCROW_READ_TOKEN }}
```

| input | default | |
|---|---|---|
| `repos` | this repository | space-separated `OWNER/REPO` list |
| `org` | | every live repository of this organization or user |
| `grace` | `1h` | slack past each schedule's longest gap |
| `issue` | `true` | keep one open issue up to date (needs `issues: write`) |
| `token` | `github.token` | a token that can read the repositories checked |
| `version` | latest | the escrow-evidence version to install |

The output `attention` is the number of workflows that need attention. The
same file is in [`examples/escrow-daily.yml`](examples/escrow-daily.yml).

## Kubernetes CronJobs

```
$ kubectl get cronjobs -A -o json | escrow k8s --from -     # or just: escrow k8s
[XX] 'default/backup' is still being scheduled but has never succeeded -- its Jobs are failing
[--] 'default/cleanup' is suspended
[OK] 'default/reports' last succeeded 27s ago, within its 1m schedule
[OK] 'default/yearly-audit' was created 1m ago; its first run is not due yet

3/4 CronJob(s) ok, 1 need attention
```

(Real output, from a k3s cluster running exactly those four CronJobs.)

A CronJob records when it was last *scheduled* and when a run last
*succeeded*. The two drifting apart is a schedule that fires while every
Job fails -- a bad image, a missing secret, a quota -- and nothing alerts,
because nothing errored at the CronJob level. `escrow k8s` compares both
with the job's own schedule (`@daily`-style aliases included), read in its
`spec.timeZone` when it has one, so a run a daylight-saving change skips
isn't reported late. Suspended jobs are listed without failing the check.
It calls `kubectl` for you (`--context`, `-n`), or reads its JSON from
`--from`.

## Your own cron jobs

<p align="center"><img src="https://raw.githubusercontent.com/MaXiMo000/escrow/main/docs/demo.svg" alt="escrow checking three jobs, then flagging a nightly backup that silently stopped pinging" width="100%"></p>

Declare what you expect in `escrow.yaml`, either as an interval:

```yaml
jobs:
  - name: nightly-backup
    interval: 26h    # a daily job, with a few hours' slack
  - name: weekly-report
    interval: 8d
```

or as the job's own cron line, so escrow knows exactly when each run is due:

```yaml
  - name: invoice-export
    schedule: "0 2 * * 1-5"    # 02:00 on weekdays
    grace: 45m                 # how long a run may take to ping (default 1h)
    timezone: Europe/Berlin    # the zone the job's cron runs in (default UTC)
```

A scheduled job is overdue when its latest run, plus the grace, has passed
with no ping at or after it, so a weekday job is quiet all weekend without
alerting, and a missed Monday run is flagged an hour after 02:00 rather
than a day later:

```
[!!] 'invoice-export' missed its run due 2026-11-16 02:00 Europe/Berlin (0 2 * * 1-5, 45m grace); last pinged 3d ago
```

Five-field cron, with ranges, steps, lists and names (`mon-fri`, `jan`).

Wrap each job, so both "it ran" and "it ran but failed" are recorded, then
check every declared job on its own schedule:

```bash
escrow run nightly-backup -- /usr/local/bin/backup.sh   # passes the job's exit code through
escrow check escrow.yaml                                # exit 1 if anything needs attention
```

`escrow ping nightly-backup` at the end of a script works too, and
`escrow ping nightly-backup --fail --exit-code 3` records a failure. Pings
land in `escrow-state.json` (`--state` to move it); jobs that finish at the
same moment take turns through a lock on `escrow-state.json.lock`, so none
overwrites another's ping.

| status | |
|---|---|
| `ok` | pinged within its interval, or since its latest scheduled run |
| `overdue` | pinged before, but not recently enough: **the job that used to run and stopped** |
| `never_seen` | declared, never once pinged: **the job that never ran at all**, or a name typo between config and script |
| `failed` | its last run reported failure (`escrow run`, `ping --fail`, `/fail`), until the next success |

A failure doesn't move `last_seen`, so a job that keeps failing also goes
`overdue` on schedule. Jobs are declared up front rather than discovered
from whatever has pinged: a job only known because it once pinged would be
invisible the day it never pinged at all.

## Across machines: `escrow serve`

When jobs run on several machines, CI runners or containers, they can't
share a state file. For a full monitoring service, use one:
[healthchecks.io](https://healthchecks.io) (hosted, or self-hosted as a
Django app) and [Uptime Kuma](https://github.com/louislam/uptime-kuma)'s
push monitors do this with dashboards, accounts and many notification
channels. `escrow serve` is the small alternative: one stdlib process, the
same `escrow.yaml`, a webhook, and nothing leaving machines you own.

```bash
export ESCROW_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe())")
export ESCROW_WEBHOOK=https://hooks.slack.com/services/...
escrow serve escrow.yaml --host 0.0.0.0
```

Jobs ping it with a POST and the token in a header:

```bash
# crontab, with ESCROW_TOKEN=... set at its top
0 3 * * *  /usr/local/bin/backup.sh && curl -fsS -X POST -H "Authorization: Bearer $ESCROW_TOKEN" https://escrow.example.net/ping/nightly-backup

# or escrow itself, which also reports failures
escrow run nightly-backup --url https://escrow.example.net -- /usr/local/bin/backup.sh
```

```yaml
# a scheduled GitHub Actions job, whose runner never shares a disk
- run: ./generate-report.sh
- if: always()
  run: |
    curl -fsS -X POST -H "Authorization: Bearer ${{ secrets.ESCROW_TOKEN }}" \
      "https://escrow.example.net/ping/weekly-report${{ job.status != 'success' && '/fail' || '' }}"
```

| endpoint | |
|---|---|
| `POST /ping/<job>` | ran and succeeded |
| `POST /ping/<job>/fail?exit_code=N` | ran and failed |
| `GET /` | a status page: every job, worst first, refreshing each minute; no scripts |
| `GET /status` | the same, as JSON |
| `GET /health` | `ok`, or `503` and what stops escrow alerting; the one route without a token |

**Alerts.** When a job's status changes -- goes quiet, fails, never showed
up, recovers -- escrow POSTs one JSON alert to the webhook: `text` (what
Slack and Mattermost read), `content` (Discord), and `job`, `status`,
`previous`, `detail` and `at` (UTC). An alert the webhook refuses or can't
be reached for waits in an outbox beside the state file (`state.json` keeps
it in `state.alerts.json`) and is retried, oldest first, after 30 seconds
and then at doubling intervals up to every 5 minutes, until accepted. The
outbox survives restarts; an alert delivered late says when the change was
detected.

**Health.** `/health` answers `503` with the reason when the checks are
failing or have stalled, or the webhook has refused alerts for longer than
two checks; a watcher thread that dies is restarted. Point your uptime
check at it: if the machine running escrow goes down, nothing else will
say so.

**Access.** Only jobs declared in `escrow.yaml` are accepted (anything else
is a 404). Every route but `/health` needs the token, as
`Authorization: Bearer <token>`, or as the password of a browser's login
prompt (any user name) for the status page; it is compared in constant
time. Pings are POST only, so a chat app's link preview or a browser's
prefetch, which only ever GET a URL, can't mark a dead job healthy.
`escrow serve` refuses to listen beyond localhost without a token; put it
behind a TLS reverse proxy (Caddy, nginx) when it's reachable from the
internet.

**In a container**, with the config read-only and the state on a volume:

```bash
docker run -d -p 8765:8765 -e ESCROW_TOKEN=... -e ESCROW_WEBHOOK=https://hooks.slack.com/services/... \
  -v ./escrow.yaml:/config/escrow.yaml:ro -v escrow-state:/data \
  ghcr.io/maximo000/escrow
```

It runs as a non-root user, and its health check is `/health`.

**Upgrading from 0.6 or earlier.** A GET ping now answers `405`. A ping
with `?token=` in its URL is still recorded but answers with a warning,
also logged once per job, and will be refused in a later release: a URL
with the token in it is kept by proxy and server logs. Send the token in
the header as above; `escrow ping --url` and `escrow run --url` already do.

## Configuration

| variable | used by | |
|---|---|---|
| `GITHUB_TOKEN` / `GH_TOKEN` | `gha` | read-only token: private repositories, higher rate limit |
| `ESCROW_TOKEN` | `serve`, `ping --url`, `run --url` | the shared token (or `--token`) |
| `ESCROW_WEBHOOK` | `serve` | where alerts go (or `--webhook`); never printed |

Secrets are read from the environment rather than `escrow.yaml`; prefer the
variables to the flags, which other local users can see in the process
list. `check`, `gha` and `k8s` exit `1` when anything needs attention;
`--version` prints the version.

## What it does not do

- **No built-in email or SMS.** A webhook reaches Slack, Discord,
  Mattermost, ntfy, PagerDuty (via its Events API) or your own endpoint.
- **One `escrow serve` is one process**, with one config, one token and one
  state file: not a multi-tenant service.
- **`gha` and `k8s` only read.** They never change a workflow or a CronJob.

## Development

```bash
pip install -e . pytest ruff==0.16.8
ruff check .
python -m pytest                  # or one file: python tests/test_serve.py
```

```
escrow/
  cli.py        the escrow command: ping, run, check, gha, k8s, serve
  config.py     escrow.yaml: loading and validation
  check.py      ok, overdue, never_seen or failed, for pinged jobs
  cron.py       five-field cron: longest gap between runs, latest due run
  duration.py   "26h", "8d" and the like
  state.py      the state file: locked updates, atomic writes
  gha.py        GitHub Actions schedules, through the REST API
  k8s.py        Kubernetes CronJobs, through kubectl
  server.py     escrow serve: pings, status page, alert outbox, health
tests/          unittest files, each runnable on its own; CI runs them on Linux, macOS and Windows
action.yml      the GitHub Action
examples/       a daily workflow that uses it
Dockerfile      the escrow serve image
site/           the project page, published to GitHub Pages
```

Security reports: see [SECURITY.md](SECURITY.md). MIT licensed.
