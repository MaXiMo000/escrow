"""escrow serve: a self-hosted dead-man's-switch in one process, stdlib only.

Jobs ping it over HTTP from wherever they run -- another machine, a
container, a scheduled GitHub Actions workflow on a runner that won't
exist tomorrow -- and it watches the clock itself, alerting a webhook the
moment a job's status changes. The same state file and the same checks as
`escrow ping` / `escrow check`, just reachable over a network.

    POST /ping/<job>                  the job ran and succeeded
    POST /ping/<job>/fail?exit_code=N the job ran and failed
    GET  /                            a status page for people
    GET  /status                      every job's current status, as JSON
    GET  /health                      "ok", or 503 and what stops escrow alerting
                                      (no token needed)

Only declared jobs are accepted (anything else is 404), so a stray or
hostile ping can't grow the state file. With a token set, every route but
/health needs it, as `Authorization: Bearer <token>` or as the password of
HTTP Basic auth (what a browser sends after asking for it).

Pings are POST only, so a link preview or a prefetch, which only ever GETs a
URL, can't mark a dead job healthy. `?token=` in a ping's URL still records
the ping but answers with a warning: a URL with the token in it ends up in
proxy and server logs.
"""
from __future__ import annotations

import base64
import hmac
import html
import http.server
import json
import pathlib
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

from .check import FAILED, NEVER_SEEN, OK, OVERDUE, _fmt, check_jobs
from .state import load_state, record_ping, save_state

POST_ONLY = ("pings are POST only, with the token in an `Authorization: Bearer` header: "
             "curl -fsS -X POST -H \"Authorization: Bearer $ESCROW_TOKEN\" <url>")
TOKEN_IN_URL = ("the token belongs in an `Authorization: Bearer` header, not the URL, where "
                "proxies and logs keep it; `?token=` on pings is deprecated and will be refused "
                "in a later release")

# After the webhook refuses an alert, the next try waits this long, doubling
# up to the cap, until one gets through.
RETRY_FIRST, RETRY_MAX = 30, 300


def send_alert(webhook: str, alert: dict, now: float) -> None:
    """POSTs one status change. `text` is what Slack, Mattermost and most
    chat webhooks read; `content` is Discord's name for the same thing."""
    arrow = f"{alert['previous']} -> " if alert["previous"] else ""
    text = f"escrow: {alert['job']} is {arrow}{alert['status'].upper()} -- {alert['detail']}"
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(alert["at"]))
    if now - alert["at"] >= 60:
        text += f" (detected {at[:10]} {at[11:16]} UTC)"
    body = json.dumps({"text": text, "content": text, "job": alert["job"],
                       "status": alert["status"], "previous": alert["previous"],
                       "detail": alert["detail"], "at": at}).encode()
    if not webhook.startswith(("https://", "http://")):
        raise ValueError("the webhook must be an http(s) URL")
    req = urllib.request.Request(webhook, data=body, method="POST",  # noqa: S310 - scheme checked above
                                 headers={"Content-Type": "application/json", "User-Agent": "escrow"})
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
        resp.read()


def _why(exc: Exception) -> str:
    """Why a delivery failed, without the webhook URL: it is a credential."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} {exc.reason}"
    if isinstance(exc, urllib.error.URLError):
        return str(exc.reason)
    return type(exc).__name__


class Watcher:
    """Owns the state file for the server's lifetime: one lock around every
    read-modify-write, so concurrent pings can't lose each other's update.

    With a webhook, alerts wait in an outbox file beside the state file
    until the webhook accepts them, so neither a refused request nor a
    restart loses one."""

    def __init__(self, jobs: list[dict], state_path: str, webhook: str | None = None,
                 clock=time.time, log=lambda msg: print(msg, file=sys.stderr, flush=True),
                 every: float = 60):
        self.jobs = jobs
        self.names = {j["name"] for j in jobs}
        self.state_path = state_path
        self.webhook = webhook
        self.clock = clock
        self.log = log
        self.lock = threading.Lock()
        self.outbox = str(pathlib.Path(state_path).with_suffix(".alerts.json"))
        saved = load_state(self.outbox) if webhook else {}
        self.last_status: dict[str, str] = saved.get("last_status", {})
        # Replaced, never changed in place: other threads may read it.
        self.queue: list[dict] = saved.get("queue", [])
        self.failures: int = saved.get("failures", 0)
        self.retry_at: float = saved.get("retry_at", 0.0)
        self.send_error: str | None = None
        self.every = every
        self.started = clock()
        self.checked_at: float | None = None
        self.check_error: str | None = None
        self.thread: threading.Thread | None = None

    def ping(self, name: str, ok: bool = True, exit_code: int | None = None) -> None:
        with self.lock:
            record_ping(self.state_path, name, self.clock(), ok=ok, exit_code=exit_code)

    def results(self) -> list[dict]:
        with self.lock:
            return check_jobs(self.jobs, load_state(self.state_path), self.clock())

    def tick(self) -> list[dict]:
        """Evaluate every job, queue an alert for each one whose status
        changed since the last tick, then deliver the queue, which goes out
        even if evaluating fails. On the first tick anything not ok alerts,
        so a job that was already broken when the server first started isn't
        missed."""
        now = self.clock()
        changed = []
        try:
            results = self.results()
            for r in results:
                prev = self.last_status.get(r["name"])
                if r["status"] != prev and not (prev is None and r["status"] == OK):
                    changed.append((r, prev))
                    self.log(f"escrow: {r['name']}: {prev or 'start'} -> {r['status']} ({r['detail']})")
            self.last_status = {r["name"]: r["status"] for r in results}
            if self.webhook:
                self.queue = self.queue + [{"job": r["name"], "status": r["status"], "previous": prev,
                                            "detail": r["detail"], "at": now} for r, prev in changed]
        finally:
            if self.webhook and (self._deliver(now) or changed):
                save_state(self.outbox, {"last_status": self.last_status, "queue": self.queue,
                                         "failures": self.failures, "retry_at": self.retry_at})
        return [r for r, _ in changed]

    def _deliver(self, now: float) -> bool:
        """Sends queued alerts oldest first and stops at the first refusal,
        backing off before the next try. True if it tried at all."""
        if not self.queue or now < self.retry_at:
            return False
        while self.queue:
            try:
                send_alert(self.webhook, self.queue[0], now)
            except Exception as exc:  # noqa: BLE001 -- any refusal means try again later
                self.failures += 1
                wait = min(RETRY_MAX, RETRY_FIRST * 2 ** min(self.failures - 1, 10))
                self.retry_at = now + wait
                self.send_error = _why(exc)
                self.log(f"escrow: webhook failed ({self.send_error}); {len(self.queue)} alert(s) "
                         f"queued, next try in {wait}s")
                return True
            self.queue = self.queue[1:]
            self.failures, self.retry_at, self.send_error = 0, 0.0, None
        return True

    def check(self) -> None:
        """One tick that never raises: a failure is logged (once, until it
        changes) and reported by /health, and the next tick tries again."""
        try:
            self.tick()
        except Exception as exc:  # noqa: BLE001 -- the watcher must outlive any one bad check
            error = f"{type(exc).__name__}: {exc}"
            if error != self.check_error:
                self.log(f"escrow: check failed, retrying every {self.every:g}s\n{traceback.format_exc().rstrip()}")
            self.check_error = error
        else:
            self.checked_at, self.check_error = self.clock(), None

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.check()
            stop.wait(self.every)

    def start(self, stop: threading.Event) -> None:
        """Runs the checks on a thread of their own. Called again, restarts
        that thread if it has died."""
        if self.thread is not None:
            if self.thread.is_alive():
                return
            self.log("escrow: the watcher thread stopped; restarting it")
        self.thread = threading.Thread(target=self.run_forever, args=(stop,),
                                       name="escrow-watcher", daemon=True)
        self.thread.start()

    def problem(self) -> str | None:
        """What stops escrow alerting right now, or None: the checks have
        died, are failing or stalled, or the webhook has refused alerts for
        longer than two checks."""
        now, late = self.clock(), 2 * self.every + 60
        if self.thread is not None and not self.thread.is_alive():
            return "the watcher thread is not running"
        if self.check_error:
            return f"checks are failing: {self.check_error}"
        quiet = now - (self.checked_at or self.started)
        if quiet > late:
            return f"no check has completed in {_fmt(quiet)}"
        queue = self.queue
        if queue and now - queue[0]["at"] > late:
            return (f"{len(queue)} alert(s) not delivered for {_fmt(now - queue[0]['at'])}"
                    + (f": {self.send_error}" if self.send_error else ""))
        return None


_LABEL = {OK: "ok", OVERDUE: "overdue", FAILED: "failed", NEVER_SEEN: "never seen"}

# Text only: nothing runs, nothing loads from elsewhere, no other site can frame
# it, and the token in the URL is never sent on as a referrer.
_PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def status_page(results: list[dict]) -> str:
    """Every declared job, worst first. Refreshes itself once a minute."""
    order = {FAILED: 0, OVERDUE: 1, NEVER_SEEN: 2, OK: 3}
    rows = "".join(
        f"<tr class='{r['status']}'><td>{html.escape(r['name'])}</td>"
        f"<td><b>{_LABEL.get(r['status'], r['status'])}</b></td>"
        f"<td>{html.escape(r['detail'])}</td></tr>"
        for r in sorted(results, key=lambda r: (order.get(r["status"], 9), r["name"])))
    bad = sum(1 for r in results if r["status"] != OK)
    summary = f"{len(results) - bad}/{len(results)} ok" + (f", {bad} need attention" if bad else "")
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=60>
<title>escrow: {html.escape(summary)}</title><style>
:root{{color-scheme:light dark;--bg:#f7f6f2;--ink:#1b1b19;--muted:#5f5d57;--rule:#e2dfd6;--ok:#2f6b3a;--bad:#a32d2d;--warn:#8a6a12}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141413;--ink:#ebe8df;--muted:#a29f95;--rule:#2e2d2a;--ok:#7fc28c;--bad:#ef9a9a;--warn:#e3c46b}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}}
main{{max-width:60rem;margin:0 auto;padding:2rem 1rem}}h1{{font-size:1.4rem;margin:0 0 .3rem}}
p{{color:var(--muted);margin:0 0 1.2rem}}table{{width:100%;border-collapse:collapse}}
td{{padding:.55rem .5rem;border-top:1px solid var(--rule);vertical-align:top;overflow-wrap:anywhere}}
td:first-child{{font-family:ui-monospace,monospace;white-space:nowrap}}
.ok b{{color:var(--ok)}}.failed b,.overdue b{{color:var(--bad)}}.never_seen b{{color:var(--warn)}}
</style></head><body><main><h1>escrow</h1><p>{html.escape(summary)}. Refreshes every minute.</p>
<table>{rows}</table></main></body></html>"""


def _basic_password(credentials: str) -> str:
    try:
        return base64.b64decode(credentials, validate=True).decode().partition(":")[2]
    except ValueError:  # not base64, or not UTF-8
        return ""


def make_handler(watcher: Watcher, token: str | None):
    warned: set[str] = set()  # jobs already logged for sending the token in the URL

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "escrow"

        def _reply(self, code: int, body, headers: dict | None = None) -> None:
            data = (json.dumps(body, indent=2) if not isinstance(body, str) else body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json" if not isinstance(body, str) else "text/plain")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self, query: dict) -> bool:
            if not token:
                return True
            scheme, _, given = self.headers.get("Authorization", "").partition(" ")
            if scheme.lower() == "basic":
                given = _basic_password(given)
            elif scheme.lower() != "bearer":
                given = (query.get("token") or [""])[0]
            return hmac.compare_digest(given.encode(), token.encode())

        def _route(self) -> None:
            url = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(url.query)
            parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/") if p]
            if parts == ["health"]:
                problem = watcher.problem()
                return self._reply(503 if problem else 200, problem or "ok")
            ping = len(parts) in (2, 3) and parts[0] == "ping" and (len(parts) == 2 or parts[2] == "fail")
            if ping and self.command != "POST":
                return self._reply(405, {"error": POST_ONLY}, {"Allow": "POST"})
            if not self._authorized(query):
                return self._reply(401, {"error": "missing or wrong token"},
                                   {"WWW-Authenticate": 'Basic realm="escrow"'})
            if parts == ["status"]:
                return self._reply(200, watcher.results())
            if parts == [] and self.command == "GET":
                data = status_page(watcher.results()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                for name, value in _PAGE_HEADERS.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return None
            if ping:
                name = parts[1]
                if name not in watcher.names:
                    return self._reply(404, {"error": f"'{name}' is not a declared job"})
                ok = len(parts) == 2
                exit_code = None
                if not ok and query.get("exit_code"):
                    try:
                        exit_code = int(query["exit_code"][0])
                    except ValueError:
                        return self._reply(400, {"error": "exit_code must be an integer"})
                watcher.ping(name, ok=ok, exit_code=exit_code)
                reply = {"job": name, "recorded": "ok" if ok else "fail"}
                if "token" in query:
                    reply["warning"] = TOKEN_IN_URL
                    if name not in warned:
                        warned.add(name)
                        watcher.log(f"escrow: '{name}' sent its token in the URL; {TOKEN_IN_URL}")
                return self._reply(200, reply)
            return self._reply(404, {"error": "not found"})

        do_GET = do_POST = _route

        def log_message(self, fmt, *args):  # quiet: the watcher logs what matters
            pass

    return Handler


def serve(jobs: list[dict], state_path: str, *, host: str, port: int, token: str | None,
          webhook: str | None, check_every: float) -> int:
    watcher = Watcher(jobs, state_path, webhook, every=check_every)
    httpd = http.server.ThreadingHTTPServer((host, port), make_handler(watcher, token))
    stop = threading.Event()
    watcher.start(stop)
    # serve_forever calls this about twice a second: it restarts a dead watcher.
    httpd.service_actions = lambda: watcher.start(stop)
    alerting = f"alerting a webhook at {urllib.parse.urlsplit(webhook).hostname}" if webhook else "no webhook"
    print(f"escrow listening on http://{host}:{httpd.server_port}  "
          f"({len(jobs)} job(s), checking every {check_every:g}s, {alerting})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        httpd.server_close()
    return 0
