"""Run: python tests/test_serve.py

escrow serve over real HTTP (a real ThreadingHTTPServer on a free port),
alerts delivered to a real local webhook receiver, and `escrow ping --url`
/ `escrow run` driving it as a job would.
"""
from __future__ import annotations

import base64
import contextlib
import http.server
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from escrow.check import FAILED, NEVER_SEEN, OK, OVERDUE
from escrow.cli import main
from escrow.config import load_config
from escrow.server import Watcher, make_handler

JOBS_YAML = "jobs:\n  - name: backup\n    interval: 1h\n  - name: report\n    interval: 1d\n"
BEARER = {"Authorization": "Bearer s3cret"}


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@contextlib.contextmanager
def webhook_receiver(refuse_first=0):
    """A webhook that answers 503 to its first `refuse_first` requests."""
    received, attempts = [], []

    class Hook(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            attempts.append(body)
            if len(attempts) > refuse_first:
                received.append(body)
            self.send_response(204 if len(attempts) > refuse_first else 503)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}/hook", received
    finally:
        srv.shutdown()
        srv.server_close()


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        time.sleep(0.01)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        (self.dir / "escrow.yaml").write_text(JOBS_YAML, encoding="utf-8")
        self.jobs = load_config(str(self.dir / "escrow.yaml"))
        self.state = str(self.dir / "state.json")

    def tearDown(self):
        self.tmp.cleanup()


class TestWatcher(Base):
    def test_alerts_fire_on_changes_only_and_reach_a_real_webhook(self):
        clock = Clock()
        with webhook_receiver() as (url, received):
            w = Watcher(self.jobs, self.state, url, clock=clock, log=lambda m: None)
            w.ping("backup")
            # First tick: 'report' never pinged -> alert; 'backup' ok -> silent.
            self.assertEqual([r["name"] for r in w.tick()], ["report"])
            self.assertEqual([r["name"] for r in w.tick()], [])  # nothing changed
            clock.now += 2 * 3600                                # backup goes quiet
            self.assertEqual([(r["name"], r["status"]) for r in w.tick()], [("backup", OVERDUE)])
            w.ping("backup", ok=False, exit_code=2)
            self.assertEqual([(r["name"], r["status"]) for r in w.tick()], [("backup", FAILED)])
            w.ping("backup")                                      # recovery is a change too
            self.assertEqual([(r["name"], r["status"]) for r in w.tick()], [("backup", OK)])
        self.assertEqual([(a["job"], a["status"]) for a in received],
                         [("report", NEVER_SEEN), ("backup", OVERDUE), ("backup", FAILED), ("backup", OK)])
        self.assertIn("exit 2", received[2]["text"])
        self.assertEqual(received[1]["text"], received[1]["content"])  # Slack and Discord both read it

    def test_a_dead_webhook_is_logged_not_fatal(self):
        logs = []
        w = Watcher(self.jobs, self.state, "http://127.0.0.1:9/nothing-listens-here", log=logs.append)
        w.tick()
        self.assertTrue(any("webhook failed" in m for m in logs))

    def test_an_alert_the_webhook_refuses_is_retried_until_delivered(self):
        clock = Clock()
        with webhook_receiver(refuse_first=2) as (url, received):
            w = Watcher(self.jobs, self.state, url, clock=clock, log=lambda m: None)
            w.ping("backup")
            w.tick()                            # 'report' never seen: refused
            clock.now += 10
            w.tick()                            # still backing off: not tried
            self.assertEqual(received, [])
            clock.now += 60
            w.tick()                            # refused again
            clock.now += 120
            w.tick()                            # delivered
            clock.now += 600
            w.tick()                            # and only once
        self.assertEqual([(a["job"], a["status"]) for a in received], [("report", NEVER_SEEN)])
        self.assertIn("detected", received[0]["text"])  # it arrived late, and says when it happened

    def test_queued_alerts_survive_a_restart_and_are_not_repeated(self):
        clock = Clock()
        with webhook_receiver(refuse_first=1) as (url, received):
            Watcher(self.jobs, self.state, url, clock=clock, log=lambda m: None).tick()
            clock.now += 60
            Watcher(self.jobs, self.state, url, clock=clock, log=lambda m: None).tick()
        self.assertEqual([(a["job"], a["status"]) for a in received],
                         [("backup", NEVER_SEEN), ("report", NEVER_SEEN)])


class TestSupervision(Base):
    def setUp(self):
        super().setUp()
        self.running = []

    def tearDown(self):
        # Stop every watcher before its files are removed.
        for stop, watcher in self.running:
            stop.set()
            watcher.thread.join(5)
        super().tearDown()

    def start(self, watcher):
        stop = threading.Event()
        self.running.append((stop, watcher))
        watcher.start(stop)
        return stop

    def test_a_failing_check_is_reported_and_retried_not_fatal(self):
        pathlib.Path(self.state).write_text('{"backup": {"last_seen": "yesterday"}}')
        logs = []
        w = Watcher(self.jobs, self.state, log=logs.append, every=0.02)
        self.start(w)
        wait_for(lambda: w.problem())
        self.assertIn("checks are failing: TypeError", w.problem())
        pathlib.Path(self.state).write_text("{}")
        wait_for(lambda: w.problem() is None)
        self.assertTrue(w.thread.is_alive())
        self.assertEqual(sum("check failed" in m for m in logs), 1)  # once, not every tick

    def test_a_watcher_thread_that_dies_is_reported_and_restarted(self):
        w = Watcher(self.jobs, self.state, log=lambda m: None, every=0.02)
        real = w.run_forever
        runs = []

        def ends_the_first_time(stop):
            runs.append(1)
            if len(runs) > 1:
                real(stop)

        w.run_forever = ends_the_first_time
        stop = self.start(w)
        w.thread.join(5)
        self.assertEqual(w.problem(), "the watcher thread is not running")
        w.start(stop)                 # what the server's supervisor calls twice a second
        wait_for(lambda: w.checked_at is not None)
        self.assertIsNone(w.problem())

    def test_queued_alerts_are_delivered_even_while_checks_fail(self):
        clock = Clock()
        with webhook_receiver(refuse_first=1) as (url, received):
            w = Watcher(self.jobs, self.state, url, clock=clock, log=lambda m: None)
            w.check()                     # both jobs never seen; the first send is refused
            pathlib.Path(self.state).write_text('{"backup": {"last_seen": "yesterday"}}')
            clock.now += 60
            w.check()                     # the check fails, and the queue still goes out
        self.assertIn("checks are failing", w.problem())
        self.assertEqual([a["job"] for a in received], ["backup", "report"])

    def test_a_stalled_check_is_reported(self):
        clock = Clock()
        w = Watcher(self.jobs, self.state, clock=clock, log=lambda m: None, every=60)
        w.check()
        self.assertIsNone(w.problem())
        clock.now += 181
        self.assertEqual(w.problem(), "no check has completed in 3m")

    def test_alerts_the_webhook_keeps_refusing_are_reported(self):
        clock = Clock()
        with webhook_receiver(refuse_first=99) as (url, _):
            w = Watcher(self.jobs, self.state, url, clock=clock, log=lambda m: None, every=60)
            w.check()
            clock.now += 120
            w.check()
            self.assertIsNone(w.problem())  # a short outage is not yet a problem
            clock.now += 120
            w.check()
        self.assertEqual(w.problem(), "2 alert(s) not delivered for 4m: HTTP 503 Service Unavailable")


class TestHttp(Base):
    def _server(self, token=None, log=None):
        self.watcher = Watcher(self.jobs, self.state, log=log or (lambda m: None))
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.watcher, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

    def _request(self, url, headers=None, method="POST"):
        req = urllib.request.Request(url, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    def _send(self, url, headers=None, method="POST"):
        status, _, body = self._request(url, headers, method)
        return status, body

    def _page(self, url, headers=None):
        return self._request(url, headers, "GET")

    def test_ping_fail_status_and_unknown_jobs(self):
        base = self._server()
        self.assertEqual(self._send(f"{base}/ping/backup")[0], 200)
        self.assertEqual(self._send(f"{base}/ping/report/fail?exit_code=7")[0], 200)
        self.assertEqual(self._send(f"{base}/ping/not-declared")[0], 404)
        self.assertEqual(self._send(f"{base}/ping/report/fail?exit_code=x")[0], 400)
        status = {r["name"]: r for r in json.loads(self._send(f"{base}/status")[1])}
        self.assertEqual(status["backup"]["status"], OK)
        self.assertEqual(status["report"]["status"], FAILED)
        self.assertIn("exit 7", status["report"]["detail"])
        self.assertNotIn("not-declared", json.loads(pathlib.Path(self.state).read_text()))

    def test_health_says_what_is_wrong(self):
        base = self._server()
        self.assertEqual(self._send(f"{base}/health"), (200, "ok"))
        pathlib.Path(self.state).write_text('{"backup": {"last_seen": "yesterday"}}')
        self.watcher.check()
        status, body = self._send(f"{base}/health")
        self.assertEqual(status, 503)
        self.assertIn("checks are failing", body)

    def test_token_is_required_everywhere_but_health(self):
        base = self._server(token="s3cret")
        self.assertEqual(self._send(f"{base}/health"), (200, "ok"))
        self.assertEqual(self._send(f"{base}/ping/backup")[0], 401)
        self.assertEqual(self._send(f"{base}/ping/backup", {"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self._send(f"{base}/ping/backup?token=wrong")[0], 401)
        self.assertEqual(self._send(f"{base}/ping/backup", BEARER)[0], 200)
        self.assertEqual(self._send(f"{base}/status", BEARER)[0], 200)

    def test_pings_are_post_only(self):
        base = self._server(token="s3cret")
        for url, headers in [(f"{base}/ping/backup", BEARER), (f"{base}/ping/backup?token=s3cret", {}),
                             (f"{base}/ping/backup/fail", BEARER)]:
            status, headers, body = self._request(url, headers, "GET")
            self.assertEqual((status, headers["Allow"]), (405, "POST"))
            self.assertIn("Authorization: Bearer", body)
        self.assertEqual(self.watcher.results()[0]["status"], NEVER_SEEN)  # a preview recorded nothing

    def test_a_token_in_the_url_still_pings_but_warns(self):
        logs = []
        base = self._server(token="s3cret", log=logs.append)
        for _ in range(2):
            status, body = self._send(f"{base}/ping/backup?token=s3cret")
            self.assertEqual(status, 200)
            self.assertIn("Authorization: Bearer", json.loads(body)["warning"])
        self.assertEqual(sum("token in the URL" in m for m in logs), 1)  # once per job
        self.assertNotIn("warning", json.loads(self._send(f"{base}/ping/backup", BEARER)[1]))
        self.assertEqual(self.watcher.results()[0]["status"], OK)

    def test_a_browser_opens_the_page_with_the_token_as_its_password(self):
        base = self._server(token="s3cret")
        status, headers, _ = self._page(f"{base}/")
        self.assertEqual((status, headers["WWW-Authenticate"]), (401, 'Basic realm="escrow"'))

        def basic(credentials):
            return {"Authorization": "Basic " + base64.b64encode(credentials).decode()}
        self.assertEqual(self._page(f"{base}/", basic(b":s3cret"))[0], 200)
        self.assertEqual(self._page(f"{base}/", basic(b"anyone:s3cret"))[0], 200)
        self.assertEqual(self._page(f"{base}/", basic(b"s3cret:wrong"))[0], 401)
        self.assertEqual(self._page(f"{base}/", {"Authorization": "Basic %%%"})[0], 401)

    def test_status_page_needs_the_token_and_lists_worst_first(self):
        base = self._server(token="s3cret")
        self.assertEqual(self._page(f"{base}/")[0], 401)
        self._send(f"{base}/ping/backup", BEARER)
        status, headers, page = self._page(f"{base}/?token=s3cret")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("1/2 ok, 1 need attention", page)
        self.assertLess(page.index(">report<"), page.index(">backup<"))  # never seen before ok
        self.assertNotIn("<script", page)

    def test_status_page_escapes_what_it_shows(self):
        from escrow.server import status_page
        page = status_page([{"name": "<b>x</b>", "status": OK, "detail": "a & b"}])
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertIn("a &amp; b", page)

    def test_cli_ping_and_run_against_the_server(self):
        base = self._server(token="t")
        quiet = contextlib.redirect_stdout(io.StringIO())
        with quiet:
            self.assertEqual(main(["ping", "backup", "--url", base, "--token", "t"]), 0)
            code = main(["run", "report", "--url", base, "--token", "t", "--",
                         sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(code, 3)  # escrow run passes the job's own exit code through
        status = {r["name"]: r for r in self.watcher.results()}
        self.assertEqual(status["backup"]["status"], OK)
        self.assertEqual(status["report"]["status"], FAILED)
        with self.assertRaises(SystemExit) as ctx:
            main(["ping", "backup", "--url", base, "--token", "wrong"])
        self.assertIn("401", str(ctx.exception))


class TestLocal(Base):
    def test_run_records_success_and_failure_locally(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["run", "backup", "--state", self.state, "--",
                                   sys.executable, "-c", "pass"]), 0)
            self.assertEqual(main(["run", "report", "--state", self.state, "--",
                                   sys.executable, "-c", "raise SystemExit(4)"]), 4)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["check", str(self.dir / "escrow.yaml"), "--state", self.state])
        self.assertEqual(code, 1)
        self.assertIn("[OK] 'backup'", out.getvalue())
        self.assertIn("[XX] 'report' last run failed (exit 4)", out.getvalue())

    def test_a_later_success_clears_a_failure(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main(["ping", "backup", "--fail", "--exit-code", "1", "--state", self.state])
            main(["ping", "backup", "--state", self.state])
            code = main(["check", str(self.dir / "escrow.yaml"), "--state", self.state, "--json"])
        self.assertEqual(code, 1)  # 'report' still never_seen
        state = json.loads(pathlib.Path(self.state).read_text())
        self.assertEqual(state["backup"]["last_status"], "ok")

    def test_serve_takes_its_secrets_from_the_environment_and_never_prints_them(self):
        with webhook_receiver() as (url, received):
            def serve_until_alerted(server):
                wait_for(lambda: len(received) == 2)
                raise KeyboardInterrupt

            env = {"ESCROW_WEBHOOK": f"{url}/T0/B0/hook-secret\n", "ESCROW_TOKEN": "token-secret"}
            printed = io.StringIO()
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(http.server.ThreadingHTTPServer, "serve_forever", serve_until_alerted), \
                    contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                code = main(["serve", str(self.dir / "escrow.yaml"), "--state", self.state,
                             "--host", "0.0.0.0", "--port", "0"])
        for thread in threading.enumerate():  # let the watcher finish before its files go
            if thread.name == "escrow-watcher":
                thread.join(5)
        self.assertEqual(code, 0)
        self.assertEqual({a["job"] for a in received}, {"backup", "report"})
        self.assertIn("alerting a webhook at 127.0.0.1", printed.getvalue())
        self.assertNotIn("secret", printed.getvalue())

    def test_a_failed_delivery_never_logs_the_webhook_url(self):
        logs = []
        w = Watcher(self.jobs, self.state, "http://127.0.0.1:9/T0/B0/hook-secret", log=logs.append)
        w.tick()
        self.assertIn("webhook failed", "\n".join(logs))
        self.assertNotIn("secret", "\n".join(logs) + str(w.problem()) + str(w.send_error))

    def test_a_webhook_that_is_not_a_url_is_refused_without_echoing_it(self):
        with mock.patch.dict(os.environ, {"ESCROW_WEBHOOK": "hooks.example.com/T0/B0/hook-secret"}), \
                mock.patch("escrow.server.serve", return_value=0), self.assertRaises(SystemExit) as ctx:
            main(["serve", str(self.dir / "escrow.yaml"), "--state", self.state])
        self.assertIn("http(s)", str(ctx.exception))
        self.assertNotIn("secret", str(ctx.exception))

    def test_serve_refuses_a_public_bind_without_a_token(self):
        with self.assertRaises(SystemExit) as ctx:
            main(["serve", str(self.dir / "escrow.yaml"), "--host", "0.0.0.0"])
        self.assertIn("without a token", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
