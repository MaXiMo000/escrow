"""Where each job's last ping is recorded: one small JSON file.

A ping reads, updates and rewrites the file while holding an exclusive lock
on a sibling `<file>.lock`, so jobs pinging at the same moment never lose
each other's update; every write is an atomic rename, so a reader never sees
half a file. Built for one host, or a shared filesystem whose locks work: a
fleet of machines pinging one file needs `escrow serve` instead.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import tempfile
import time


def load_state(path: str) -> dict:
    p = pathlib.Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # A corrupted state file, or --state pointed at something that
        # isn't a plain file at all (a directory, a broken symlink), reads
        # as "nothing has ever pinged," not a crash -- the next real ping
        # repairs it, and in the meantime every job just reads as
        # never_seen, which is honest: this file is exactly what would
        # tell us otherwise, and it can't right now.
        return {}


def save_state(path: str, state: dict) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # Write to a temp file in the same directory, then atomically rename --
    # a crash mid-write leaves the previous, valid state file intact
    # instead of a half-written, unparseable one.
    fd, tmp_path = tempfile.mkstemp(dir=p.parent, prefix=".escrow-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp_path, p)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


@contextlib.contextmanager
def _locked(path: str):
    """Holds an exclusive lock on `<path>.lock`, a file that is never
    replaced (the state file itself is, on every write). The OS drops the
    lock if the process dies holding it."""
    lock = pathlib.Path(path).with_name(pathlib.Path(path).name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "ab") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            # LK_LOCK would retry only once a second, ten times; poll instead.
            deadline = time.monotonic() + 30
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.005)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
            yield


def record_ping(path: str, job_name: str, when: float, *, ok: bool = True,
                exit_code: int | None = None) -> None:
    """ok=True: the job ran and succeeded (last_seen moves forward).
    ok=False: it ran and failed -- recorded without moving last_seen, so a
    job that keeps failing still goes overdue on schedule as well."""
    with _locked(path):
        state = load_state(path)
        record = state.get(job_name, {})
        if ok:
            record = {"last_seen": when, "last_status": "ok"}
        else:
            record.update({"last_status": "fail", "failed_at": when, "exit_code": exit_code})
        state[job_name] = record
        save_state(path, state)
