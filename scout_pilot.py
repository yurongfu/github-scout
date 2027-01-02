"""Scout Pilot | Python 3.10+, macOS or Linux. No external Python dependencies.

Run python3 scout_pilot.py test offline. With Codex CLI signed into ChatGPT,
use 'check' for one observation or 'watch' for foreground polling every minute.
Use 'pause' in another terminal to persist a stop, 'resume' to allow polling,
'history' to inspect local decisions and Ctrl-C to quit. Run as a normal user.

Only reads limits and the published feed. No model turns, clone, builds or push.
A 20% reserve cannot be guaranteed for in-flight model calls, so there is no
execution switch. One local database per OS user. Use a single monitoring host.
"""

import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import time
import unittest
import urllib.request

FEED = "https://raw.githubusercontent.com/yurongfu/github-scout/main/data/feed.json"


def read_limits():
    messages = [
        dict(id=1, method="initialize", params=dict(
            clientInfo=dict(name="scout_pilot", title="Scout Pilot", version="0.1"))),
        dict(method="initialized", params={}),
        dict(id=2, method="account/rateLimits/read", params={}),
    ]
    with subprocess.Popen(["codex", "app-server"], cwd=Path.home(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True,
                          start_new_session=True) as proc:
        try:
            for request in messages:
                proc.stdin.write(json.dumps(request) + "\n")
                proc.stdin.flush()
                if "id" not in request:
                    continue
                for line in proc.stdout:
                    response = json.loads(line)
                    if response.get("id") == request["id"]:
                        if "result" not in response:
                            raise ValueError("Codex request rejected")
                        break
                else:
                    raise EOFError()
            return response["result"]
        finally:
            if proc.poll() is None:
                proc.kill()


def inspect(data, now):
    limits = (data["rateLimitsByLimitId"]["codex"]
              if data.get("rateLimitsByLimitId") is not None else data["rateLimits"])
    if limits.get("limitId") != "codex" or limits.get("rateLimitReachedType"):
        raise ValueError("wrong or blocked bucket")
    windows = {}
    for key in ("primary", "secondary"):
        entry = limits[key]
        mins, used, reset = (entry[k] for k in
                             ("windowDurationMins", "usedPercent", "resetsAt"))
        if (type(mins) is not int or mins not in (300, 10080)
                or type(used) is not int or not 0 <= used <= 100
                or type(reset) is not int or not 0 < reset - now <= mins * 60):
            raise ValueError("invalid window")
        windows[mins] = (100 - used, reset)
    remaining, reset = windows[300]
    week, weekly_reset = windows[10080]
    eligible = (300 < reset - now <= 1800 and remaining > 70
                and week >= 40 and weekly_reset - now > 300)
    return remaining, week, reset, eligible


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("redirect blocked")


def refresh():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(urllib.request.Request(FEED, headers={"Cache-Control": "no-cache"}),
                     timeout=5) as response:
        raw = response.read(262145)
        if len(raw) > 262144 or response.status != 200:
            raise ValueError("invalid feed")
        return json.loads(raw)


def choose(feed, today, seen):
    age = (today - dt.date.fromisoformat(feed["date"])).days
    if feed["schema_version"] != 1 or not 0 <= age <= 1:
        raise ValueError("old or unknown feed")
    choices = []
    for item in feed["repos"]:
        name, score = item["full_name"], item["score"]
        if (re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", name)
                and name.lower() not in seen and type(score) in (float, int)
                and math.isfinite(score) and 0 <= score <= 100):
            choices.append((score, name))
    return max(choices)[1] if choices else None


def setup(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS windows(reset INTEGER PRIMARY KEY, candidate TEXT);
        CREATE TABLE IF NOT EXISTS control(id INTEGER PRIMARY KEY, paused INTEGER);
        INSERT OR IGNORE INTO control VALUES(1,0);
    """)


def paused(db):
    return db.execute("SELECT paused FROM control WHERE id=1").fetchone() != (0,)


def claim(db, reset):
    with db:
        return db.execute("""INSERT OR IGNORE INTO windows(reset)
            SELECT ? WHERE EXISTS(SELECT 1 FROM control WHERE id=1 AND paused=0)""",
                          (reset,)).rowcount == 1


def check(db):
    if paused(db):
        return "paused"
    start = time.time()
    limits = read_limits()
    now = time.time()
    if not 0 <= now - start < 10:
        raise TimeoutError()
    left, week, reset, eligible = inspect(limits, now)
    info = f"5h={left}% week={week}% reset={reset}"
    if not eligible or reset - now <= 311 or not claim(db, reset):
        return info + " | skipped"
    # Commit the claim before the network request. Never retry a failed window.
    feed = refresh()
    seen = {row[0].lower() for row in db.execute(
        "SELECT candidate FROM windows WHERE candidate IS NOT NULL")}
    name = choose(feed, dt.datetime.now(dt.timezone.utc).date(), seen)
    if paused(db) or not 0 <= time.time() - start < 10 or time.time() >= reset - 300:
        return "cancelled"
    with db:
        db.execute("UPDATE windows SET candidate=? WHERE reset=?", (name, reset))
    return info + " | preview only: " + (name or "no new candidate")


def timeout(*_):
    raise TimeoutError()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices="test check watch pause resume history".split())
    cmd = parser.parse_args().command
    if cmd == "test":
        unittest.main(argv=["scout_pilot"])
        return
    os.umask(0o077)
    state = Path.home() / ".scout-pilot"
    state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink() or state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise PermissionError("Private state directory required")
    db = sqlite3.connect(state / "monitor.sqlite", timeout=2)
    setup(db)
    if cmd in ("pause", "resume"):
        with db:
            db.execute("UPDATE control SET paused=? WHERE id=1", (cmd == "pause",))
        print("paused" if paused(db) else "monitor enabled")
        return
    if cmd == "history":
        for row in db.execute("SELECT * FROM windows ORDER BY reset DESC LIMIT 30"):
            print(*row)
        return
    signal.signal(signal.SIGALRM, timeout)
    while True:
        try:
            signal.alarm(10)
            print(check(db), flush=True)
        except Exception as exc:
            print("Blocked:", type(exc).__name__, "Check Codex login, limits and feed.", flush=True)
            if cmd == "check":
                raise SystemExit(1)
        finally:
            signal.alarm(0)
        if cmd != "watch":
            return
        time.sleep(60)


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.short = dict(windowDurationMins=300, usedPercent=29, resetsAt=1800)
        self.long = dict(windowDurationMins=10080, usedPercent=60, resetsAt=50000)
        self.data = dict(rateLimits=dict(limitId="codex", primary=self.short, secondary=self.long))
        self.db = sqlite3.connect(":memory:")
        setup(self.db)
        self.addCleanup(self.db.close)

    def test_thresholds(self):
        for used, reset, ok in [(29, 1800, True), (30, 1800, False),
                                (0, 1801, False), (0, 300, False)]:
            self.short.update(usedPercent=used, resetsAt=reset)
            self.assertEqual(inspect(self.data, 0)[-1], ok)

    def test_week(self):
        self.long["usedPercent"] = 61
        self.assertFalse(inspect(self.data, 0)[-1])

    def test_bad_data(self):
        for value in (None, -1, False, 101, "0"):
            self.long["usedPercent"] = value
            with self.assertRaises(ValueError):
                inspect(self.data, 0)

    def test_pause(self):
        self.db.execute("UPDATE control SET paused=1")
        self.assertEqual(check(self.db), "paused")
        self.assertFalse(claim(self.db, 1800))

    def test_once(self):
        self.assertTrue(claim(self.db, 1800))
        self.assertFalse(claim(self.db, 1800))
        self.assertTrue(claim(self.db, 19800))

    def test_feed(self):
        day = dt.date(2027, 1, 2)
        feed = dict(schema_version=1, date=day.isoformat(), repos=[
            dict(full_name="bad/$(cmd)", score=100), dict(full_name="a/b", score=60)])
        self.assertEqual(choose(feed, day, set()), "a/b")
        self.assertIsNone(choose(feed, day, {"a/b"}))
        with self.assertRaises(ValueError):
            choose(feed, day + dt.timedelta(days=2), set())


if __name__ == "__main__":
    main()
