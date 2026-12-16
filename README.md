# escrow

[![ci](https://github.com/MaXiMo000/escrow/actions/workflows/ci.yml/badge.svg)](https://github.com/MaXiMo000/escrow/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/escrow-evidence)](https://pypi.org/project/escrow-evidence/)

**A dead-man's-switch for cron jobs, GitHub Actions schedules, and systemd
timers: flags silence, not just failure.**

<p align="center"><img src="https://raw.githubusercontent.com/MaXiMo000/escrow/main/docs/demo.svg" alt="escrow checking three jobs, then flagging a nightly backup that silently stopped pinging" width="100%"></p>

A scheduled job that throws an exception gets logged, maybe alerted on.
One that silently *stops running* — a cron entry removed by a bad deploy,
a systemd timer disabled and forgotten, a token that expired weeks ago —
produces nothing: no error, no log line, no exit code to check. "No
alert" and "everything's fine" look identical to anything that only
watches for failure. `escrow` watches for the third thing: quiet.

```
$ escrow check escrow.yaml
[!!] 'nightly-backup' last pinged 1d ago, past its 26h interval
[??] 'weekly-report' has never pinged in -- it may have never run, or is pinging under a different name

0/2 ok, 2 need attention
```

(Real output. `nightly-backup` pinged in on time once, then its clock was
wound forward 30 hours past its 26h interval; `weekly-report` never pinged
at all.)

## Install

```
pip install escrow-evidence   # the command it installs is `escrow`
```

(`escrow` was already taken on PyPI, so the package is `escrow-evidence`; the command
is still `escrow`.)

## Use

Declare what you're expecting, in `escrow.yaml`:

```yaml
jobs:
  - name: nightly-backup
    interval: 26h    # a daily job, with a few hours' slack
  - name: weekly-report
    interval: 8d
```

Or give the job's own cron line, so escrow knows exactly when each run is
due:

```yaml
  - name: invoice-export
    schedule: "0 2 * * 1-5"    # 02:00 on weekdays
    grace: 45m                 # how long a run may take to ping (default 1h)
    timezone: Europe/Berlin    # the zone the job's cron runs in (default UTC)
```

A scheduled job is overdue when its latest run, plus the grace, has passed
with no ping at or after it:

```
[!!] 'nightly-backup' missed its run due 2026-11-18 01:00 UTC (0 1 * * *, 30m grace); last pinged 1d ago
```

So a weekday job is quiet all weekend without alerting, and a missed Monday
run is flagged an hour after 02:00 rather than a day later, which an
interval can't do. Five-field cron, with ranges, steps, lists and names
(`mon-fri`, `jan`).

### On one machine

Wrap the job, so both "it ran" and "it ran but failed" get recorded:

```bash
escrow run nightly-backup -- /usr/local/bin/backup.sh
```

(`escrow run` passes the job's own exit code through, so cron and systemd
still see the failure. `escrow ping nightly-backup` at the end of a
script works too; `escrow ping nightly-backup --fail --exit-code 3`
records a failure.) Then, on its own schedule, check every declared job:

```bash
escrow check escrow.yaml     # exit 1 if anything is overdue, failed or never seen
```

Pings land in `escrow-state.json` (`--state` to move it). Jobs that finish at
the same moment take turns through a lock on `escrow-state.json.lock`, so
none overwrites another's ping.

### Across machines, CI runners, containers: `escrow serve`

A state file only works when the job and the check share a disk -- and a
checker on the same box as the job dies with it. `escrow serve` runs the
switch as a small HTTP service instead (stdlib only, one process, on a
machine you own): jobs ping it from anywhere, and it watches the clock
itself.

```bash
export ESCROW_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe())")
export ESCROW_WEBHOOK=https://hooks.slack.com/services/...
escrow serve escrow.yaml --host 0.0.0.0
```

Jobs ping it with nothing but curl, as a POST with the token in a header:

```bash
# crontab (ESCROW_TOKEN=... set at the top of it)
0 3 * * *  /usr/local/bin/backup.sh && curl -fsS -X POST -H "Authorization: Bearer $ESCROW_TOKEN" https://escrow.example.net/ping/nightly-backup
```

or with escrow itself, which also reports failures:

```bash
escrow run nightly-backup --url https://escrow.example.net -- /usr/local/bin/backup.sh
```

Open `https://escrow.example.net/` in a browser for a status page: every
job, worst first, refreshing itself once a minute. The browser asks for a
user name and password: the password is the token, and any user name will
do. The page runs no script and loads nothing from anywhere. `/status` returns the same as JSON,
and `/health` (no token) is for your uptime check: it answers `ok`, or `503`
with what stops escrow alerting right now (the checks failing or stalled, or
alerts the webhook has refused for longer than two checks). A watcher thread
that dies is restarted.

In a container, with the config mounted read-only and the state on a volume
so a restart doesn't forget when each job last pinged:

```bash
docker run -d -p 8765:8765 -e ESCROW_TOKEN=... -e ESCROW_WEBHOOK=https://hooks.slack.com/services/... \
  -v ./escrow.yaml:/config/escrow.yaml:ro -v escrow-state:/data \
  ghcr.io/maximo000/escrow
```

It runs as a non-root user and refuses to start without `ESCROW_TOKEN`,
since it listens beyond localhost.

A scheduled GitHub Actions workflow -- whose runner won't exist tomorrow,
so it can never share a state file -- pings the same way:

```yaml
- run: ./generate-report.sh
- if: always()
  run: |
    curl -fsS -X POST -H "Authorization: Bearer ${{ secrets.ESCROW_TOKEN }}" \
      "https://escrow.example.net/ping/weekly-report${{ job.status != 'success' && '/fail' || '' }}"
```

Whenever a job's status changes -- goes quiet, fails, never showed up,
recovers -- escrow POSTs one JSON alert to the webhook. The payload
carries `text` (what Slack and Mattermost webhooks read) and `content`
(Discord), plus `job`, `status`, `previous`, `detail` and `at` (when the
change was seen, UTC) for anything else. Alerts fire on changes only, never
repeatedly for the same state.

An alert the webhook refuses or can't be reached for is not dropped: it
waits in an outbox beside the state file (`state.json` keeps it in
`state.alerts.json`) and is retried, oldest first, after 30 seconds and then
at doubling intervals up to every 5 minutes, until the webhook accepts it.
The outbox survives restarts, and an alert delivered late says when the
change was detected.

| endpoint | |
|---|---|
| `POST /ping/<job>` | ran and succeeded |
| `POST /ping/<job>/fail?exit_code=N` | ran and failed |
| `GET /` | the status page |
| `GET /status` | every job's status, as JSON |
| `GET /health` | `ok`, or `503` and what stops escrow alerting -- the one route that needs no token |

Only jobs declared in `escrow.yaml` are accepted (anything else is a 404),
so a stray ping can't grow the state. The token is required on every
other route, as `Authorization: Bearer <token>` (or as a browser's Basic
auth password), and compared in constant time; `escrow serve` refuses to
listen beyond localhost without one, since anyone who can reach the port
could otherwise mark a dead job healthy. Put it behind your usual TLS
reverse proxy (Caddy, nginx) when it's reachable from the internet.

Pings are POST only: a chat app's link preview or a browser's prefetch,
which only ever GET a URL, can't mark a dead job healthy. Upgrading from
0.6 or earlier: a GET ping now answers `405`, and a ping with `?token=` in
its URL is still recorded but answers with a warning (also logged once per
job) and will be refused in a later release, because a URL with the token
in it is kept by proxy and server logs. Move the token into the header as
above; `escrow ping --url` and `escrow run --url` already send it there.

## Scheduled GitHub Actions, with nothing to wire up

```
$ escrow gha pydantic/pydantic nodejs/node
[XX] pydantic/pydantic: 'Dependencies Check (dependencies-check.yml)' ran on schedule 12h ago and failed
[OK] nodejs/node: 'Commit Queue (commit-queue.yml)' ran on schedule 4m ago, within its 5m schedule
[OK] nodejs/node: 'Major Release (major-release.yml)' ran on schedule 223d ago, within its 365d schedule
[--] nodejs/node: 'Auto Start CI (auto-start-ci.yml)' is disabled manually
...
```

(Real output, 2026-09-26, trimmed. pydantic's scheduled dependency check
had failed on every scheduled run shown -- Sept 19, 23 and 26.)

A scheduled workflow goes quiet in ways that raise nothing: GitHub
**disables the schedule after 60 days without repository activity**,
scheduled runs get dropped under load, a cron edit leaves one that never
fires. `escrow gha OWNER/REPO` reads each workflow's own `cron:` lines,
works out the longest gap they should ever leave (in UTC, over two years,
so monthly and yearly schedules are right), and compares it with the last
scheduled run the Actions API has on record. No ping step, no change to
the workflow. Set `GITHUB_TOKEN` for private repositories or more than a
few repos an hour; `--grace` (default `1h`) absorbs GitHub starting
scheduled runs late.

The latest scheduled run counts as failing when it ended any way but
success: failed, timed out, failed to start, cancelled, or waiting for an
approval. A run GitHub marked skipped (the workflow's own `if:` conditions
chose to do nothing) or one still in progress counts as having run; the
`--json` report carries each run's `conclusion`.

`--org NAME` checks every live repository of an organization or user
(archived repos and forks are skipped: schedules never run there), eight at
a time. A workflow added less than one schedule ago reads as waiting for its
first run, not as missing.

```
$ escrow gha --org pallets
[XX] pallets/itsdangerous: 'Lock inactive closed issues (lock.yaml)' ran on schedule 28m ago and failed
[--] pallets/pallets-sphinx-themes: 'Lock inactive closed issues (lock.yaml)' was disabled by GitHub after 60 days without repository activity -- its schedule no longer runs, and nothing said so
...
4/8 scheduled workflow(s) ok, 4 need attention
```

Run on its author's own account, it found two security scans GitHub had
quietly disabled, and a weekly CI whose last two scheduled runs had failed:
Docker Hub had started refusing `minio/minio` pulls, which only the
scheduled job's S3 test touched. (That one had been fixed two days
earlier, when a pull request's CI hit the same error -- but not because
anything had noticed the schedule failing.)

A GitHub Action runs it daily and keeps **one** issue up to date, closing
it when everything is running again -- see `examples/escrow-daily.yml`.

## Kubernetes CronJobs, with nothing to wire up

```
$ kubectl get cronjobs -A -o json | escrow k8s --from -     # or just: escrow k8s
[XX] 'default/backup' is still being scheduled but has never succeeded -- its Jobs are failing
[--] 'default/cleanup' is suspended
[OK] 'default/reports' last succeeded 27s ago, within its 1m schedule
[OK] 'default/yearly-audit' was created 1m ago; its first run is not due yet

3/4 CronJob(s) ok, 1 need attention
```

(Real output, from a k3s cluster running exactly those four CronJobs.) A
CronJob records when it was last *scheduled* and when a run last
*succeeded*; the two drifting apart is a schedule that fires while every
Job fails -- a bad image, a missing secret, a quota -- and nothing alerts,
because nothing errored at the CronJob level. `escrow k8s` compares both
against the job's own schedule (`@daily`-style aliases included), read in
its `spec.timeZone` when it has one, so a run that a daylight-saving change
skips isn't reported late. It names
suspended jobs without failing on them, and calls `kubectl` for you
(`--context`, `-n`) or reads its JSON from `--from`.

Across eight large repositories (django, pydantic, home-assistant, fastapi,
vite, cpython, node, rust) it checked 41 scheduled workflows in about a
minute. One pass also showed why silence is confirmed twice: the filtered
runs list briefly served week-old pages for three of them, so a workflow is
only called overdue after an unfiltered query agrees.



| Status | Meaning |
|---|---|
| `ok` | Pinged within its declared interval. |
| `overdue` | Pinged before, but not recently enough -- **the job that used to run and stopped.** |
| `never_seen` | Declared in `escrow.yaml`, never once recorded a ping -- **the job that never ran at all**, or a typo between the name in the config and the name in the script. |
| `failed` | Its last run reported failure (`escrow run`, `ping --fail`, `/fail`), until the next success. |

`overdue` and `never_seen` are deliberately different statuses, not one
"bad" bucket: an operator debugs "this stopped" and "this never started"
differently. A failure doesn't move `last_seen`, so a job that keeps
failing also goes `overdue` on schedule. Jobs are declared in
`escrow.yaml` up front, not discovered from whatever happens to have
pinged -- a job that's only "known" because it once pinged would be
exactly as invisible as before the first time it silently stopped.

Exit code is `1` if anything isn't `ok`.

## What this does NOT do

- **One `escrow serve` is one process.** If the machine running it dies,
  nothing alerts about *that* -- put its `/health` behind whatever uptime
  check you already have, or run the check from somewhere else.
- **Webhook alerts only.** No built-in email or SMS: a webhook reaches
  Slack, Discord, Mattermost, ntfy, PagerDuty (via Events API) or your own
  endpoint without escrow carrying an SMTP client.
- **Not a multi-tenant service.** One config, one token, one state file.

## Compared to a hosted dead-man's-switch

[healthchecks.io](https://healthchecks.io), [Cronitor](https://cronitor.io),
and [Dead Man's Snitch](https://deadmanssnitch.com) solve the same problem
as a real, mature, hosted service: your job pings a URL over HTTPS, and
their infrastructure -- not yours -- watches the clock and sends email/
Slack/SMS/PagerDuty when a ping is late. If you want alerting that works
without you also solving alerting, and don't mind a third party knowing
when your jobs run, one of those is very likely the better choice --
escrow doesn't compete with that and isn't trying to.

escrow's tradeoff runs the other way: nothing leaves machines you own.
There's no account, no third party ever learns your job names or
schedule, and the whole state is one JSON file you can read, back up or
delete. `escrow check` alone needs no server at all; `escrow serve` adds
the watching and alerting a hosted service would give you, in one stdlib
process, when your jobs live on more than one machine.

Healthchecks.io's own open-source server can also be self-hosted, and is
the better pick if you want its dashboard, team accounts and dozens of
integrations -- at the cost of running a Django app and a database.
escrow is for when a YAML file, one process and a webhook are all the
operational weight a job's dead-man's-switch deserves.

## Tests

```
pip install -e .
python tests/test_duration.py   # "26h", "8d" -> seconds
python tests/test_config.py     # escrow.yaml validation
python tests/test_state.py      # the ping record: real files, real temp dirs
python tests/test_check.py      # ok / overdue / never_seen classification
python tests/test_cli.py        # the real CLI entry point, real files, real argv
python tests/test_serve.py      # escrow serve over real HTTP, alerts to a real webhook receiver
python tests/test_gha.py        # cron gaps, and scheduled-workflow statuses against a fake API
python tests/test_k8s.py        # CronJob statuses: ok, failing, overdue, suspended, not yet due
```

Two tests exist because testing an actual misconfigured `--state`
(pointed at a directory instead of a file) found a real gap: `load_state`
only caught `JSONDecodeError`, so `IsADirectoryError` -- also an `OSError`
-- escaped as a raw traceback instead of the same graceful "nothing
recorded yet" every other unreadable state file gets.

MIT licensed.
