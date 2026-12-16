"""Run: python tests/test_gha.py"""
from __future__ import annotations

import datetime as dt
import itertools
import pathlib
import sys
import time
import unittest
import zoneinfo

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from escrow import cron
from escrow.check import FAILED, NEVER_SEEN, OK, OVERDUE
from escrow.gha import DISABLED, CronError, check_repo, longest_gap

NOW = dt.datetime(2026, 9, 26, 12, 0, tzinfo=dt.timezone.utc)
H = dt.timedelta(hours=1)


def every_run_gap(crons, tz=dt.timezone.utc):
    """The longest gap found by placing every run of the same two years, as
    wall time in `tz`; a wall time the clock skips does not run."""
    runs = set()
    for expr in crons:
        minute, hour, dom, month, dow, dom_any, dow_any = cron._parsed(expr)
        for offset in range(731):
            day = dt.date(2025, 1, 1) + dt.timedelta(days=offset)
            if cron._day_matches(day, month, dom, dow, dom_any, dow_any):
                for wall in (dt.datetime(day.year, day.month, day.day, h, m) for h in hour for m in minute):
                    at = wall.replace(tzinfo=tz).astimezone(dt.timezone.utc)
                    if at.astimezone(tz).replace(tzinfo=None) == wall:
                        runs.add(at)
    return max(b - a for a, b in itertools.pairwise(sorted(runs)))


class TestLongestGap(unittest.TestCase):
    def test_common_schedules(self):
        self.assertEqual(longest_gap(["*/5 * * * *"]), dt.timedelta(minutes=5))
        self.assertEqual(longest_gap(["0 3 * * *"]), dt.timedelta(days=1))
        self.assertEqual(longest_gap(["30 5 * * 1-5"]), dt.timedelta(days=3))  # Fri -> Mon
        self.assertEqual(longest_gap(["0 0 1 * *"]), dt.timedelta(days=31))
        self.assertEqual(longest_gap(["0 0 1 1 *"]), dt.timedelta(days=365))

    def test_several_lines_are_one_schedule(self):
        self.assertEqual(longest_gap(["0 */6 * * *", "30 1 * * *"]), 6 * H)

    def test_day_of_month_or_day_of_week(self):
        # Standard cron: with both restricted, either one fires it.
        self.assertEqual(longest_gap(["0 0 13 * 5"]), dt.timedelta(days=7))

    def test_names_and_sunday_as_seven(self):
        self.assertEqual(longest_gap(["0 0 * * SUN"]), longest_gap(["0 0 * * 7"]))

    def test_agrees_with_placing_every_run(self):
        for crons in (["*/5 * * * *"], ["15,45 9-17 * * 1-5"], ["*/7 */5 * * *"],
                      ["0 0 * * 0", "0 12 1 * *"], ["0 22 * * 1-5", "0 2 * * 6"],
                      ["0 0 29 2,3 *"], ["5 4 * * sun", "*/20 0-2 15 * *"]):
            with self.subTest(crons=crons):
                self.assertEqual(longest_gap(crons), every_run_gap(crons))

    def test_agrees_with_placing_every_run_across_clock_changes(self):
        for zone in ("America/New_York", "Europe/Berlin", "Australia/Lord_Howe"):
            tz = zoneinfo.ZoneInfo(zone)
            for crons in (["30 2 * * *"], ["0 */6 * * *"], ["*/30 1-3 * * *"],
                          ["0 2 * * 0", "45 1 * * 1-5"], ["*/10 * * * *"]):
                with self.subTest(zone=zone, crons=crons):
                    self.assertEqual(longest_gap(crons, tz), every_run_gap(crons, tz))
        # New York skips 02:30 on the day it springs forward, so that run is missing.
        self.assertEqual(longest_gap(["30 2 * * *"], zoneinfo.ZoneInfo("America/New_York")),
                         dt.timedelta(hours=47))

    def test_a_schedule_of_every_minute_is_quick(self):
        started = time.perf_counter()
        self.assertEqual(longest_gap(["* * * * *"]), dt.timedelta(minutes=1))
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_nonsense_is_an_error_not_a_pass(self):
        for bad in ("* * *", "61 * * * *", "0 0 31 2 *"):
            with self.assertRaises(CronError):
                longest_gap([bad])


def fake_api(runs, state="active", cron="0 3 * * *", unfiltered=None, created=None,
             repos=None):
    def get(path, raw=False):
        if raw:
            return f"on:\n  schedule:\n    - cron: '{cron}'\n"
        if path.endswith("/workflows?per_page=100"):
            return {"workflows": [{"id": 1, "name": "Nightly", "state": state,
                                   "path": ".github/workflows/nightly.yml",
                                   "created_at": created or "2020-01-01T00:00:00Z"}]}
        if "event=schedule" in path:
            return {"workflow_runs": runs}
        return {"workflow_runs": unfiltered if unfiltered is not None else runs}
    return get


def run(ago, conclusion="success"):
    return {"created_at": (NOW - ago).isoformat().replace("+00:00", "Z"),
            "conclusion": conclusion, "event": "schedule"}


class TestCheckRepo(unittest.TestCase):
    def status(self, **kw):
        return check_repo("o/r", NOW, H, get=fake_api(**kw))[0]["status"]

    def test_statuses(self):
        self.assertEqual(self.status(runs=[run(20 * H)]), OK)
        self.assertEqual(self.status(runs=[run(3 * 24 * H)]), OVERDUE)
        self.assertEqual(self.status(runs=[run(2 * H, "failure")]), FAILED)
        self.assertEqual(self.status(runs=[]), NEVER_SEEN)

    def test_every_conclusion_but_success_is_failing(self):
        for conclusion, said in [("failure", "failed"), ("timed_out", "timed out"),
                                 ("startup_failure", "failed to start"), ("cancelled", "was cancelled"),
                                 ("action_required", "is waiting for approval"), ("stale", "ended stale")]:
            with self.subTest(conclusion=conclusion):
                r = check_repo("o/r", NOW, H, get=fake_api(runs=[run(2 * H, conclusion)]))[0]
                self.assertEqual((r["status"], r["conclusion"]), (FAILED, conclusion))
                self.assertTrue(r["detail"].endswith(f"2h ago and {said}"), r["detail"])

    def test_skipped_and_still_running_count_as_ran(self):
        for conclusion in ("success", "skipped", "neutral", None):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(self.status(runs=[run(2 * H, conclusion)]), OK)
        r = check_repo("o/r", NOW, H, get=fake_api(runs=[run(2 * H, None)]))[0]
        self.assertIn("started on schedule 2h ago and is still running", r["detail"])

    def test_a_workflow_newer_than_its_schedule_is_waiting_not_missing(self):
        # Seen live: a weekly workflow added three days ago read as "never run".
        fresh = (NOW - 3 * 24 * H).isoformat().replace("+00:00", "Z")
        r = check_repo("o/r", NOW, H, get=fake_api(runs=[], cron="0 0 * * 1", created=fresh))[0]
        self.assertEqual(r["status"], OK)
        self.assertIn("first scheduled run is due", r["detail"])
        stale = (NOW - 30 * 24 * H).isoformat().replace("+00:00", "Z")
        r = check_repo("o/r", NOW, H, get=fake_api(runs=[], cron="0 0 * * 1", created=stale))[0]
        self.assertEqual(r["status"], NEVER_SEEN)

    def test_an_org_lists_live_repos_only(self):
        from escrow.gha import owner_repos
        pages = {1: [{"full_name": f"o/r{i}"} for i in range(100)],
                 2: [{"full_name": "o/old", "archived": True}, {"full_name": "o/copy", "fork": True},
                     {"full_name": "o/last"}]}

        def get(path, raw=False):
            if path == "/orgs/o":
                return {}
            return pages[int(path.rsplit("page=", 1)[1])]
        names = owner_repos("o", get)
        self.assertEqual((len(names), names[-1]), (101, "o/last"))

    def test_github_disabling_the_schedule_is_reported(self):
        result = check_repo("o/r", NOW, H, get=fake_api(runs=[], state="disabled_inactivity"))[0]
        self.assertEqual(result["status"], DISABLED)
        self.assertNotIn("intentional", result)
        manual = check_repo("o/r", NOW, H, get=fake_api(runs=[], state="disabled_manually"))[0]
        self.assertTrue(manual["intentional"])

    def test_a_stale_filtered_page_is_rechecked_before_calling_it_silent(self):
        # Seen live: the event=schedule list returned a week-old run for
        # django while its newest scheduled run was hours old.
        self.assertEqual(self.status(runs=[run(7 * 24 * H)],
                                     unfiltered=[run(10 * H), run(7 * 24 * H)]), OK)


if __name__ == "__main__":
    unittest.main()
