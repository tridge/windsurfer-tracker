#!/usr/bin/env python3
"""
Email an alert when an event's live wind or ECMWF forecast stops updating, and again
when it recovers (one email per change, no repeats).

Checks every <html-dir>/<eid>/wind.json and forecast.json:
  wind.json      the reading (obs_ts) is older than max(30 min, 2 x report_interval_s + 15 min),
                 or has no reading time or wind speed, or a time well in the future
  forecast.json  "updated" is more than 8 hours old (ECMWF runs every 6 hours) or in the
                 future, or there is no forecast wind in it
A file that can't be read, or has gone while its event directory is still there, is a
failure too; removing the event directory stops its checks.
Events in --day-only are fetched in daylight only (e.g. the Weather Underground crons):
their wind is only checked from --day-start to --day-end in the station's timezone.
State is kept in --state so each problem is reported once; changes are saved before the
email is sent, and one that couldn't be sent goes with the next run's.

Examples (cron, every 10 minutes):
  python3 scripts/wind_watchdog.py --to ADDRESS --day-only 13,14
  python3 scripts/wind_watchdog.py --to ADDRESS --dry-run     # print, don't send or save
  python3 scripts/wind_watchdog.py --to ADDRESS --test        # send a test email
"""

import argparse
import datetime
import email.utils
import glob
import json
import math
import os
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from parkdale_wind import atomic_write  # noqa: E402

TRACKER = os.path.expanduser("~/tracker")
FORECAST_OLD_S = 8 * 3600
FROM = "tracker@wstracker.org"   # the sender postfix lets the tracker user use


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def hhmm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def ago(s):
    s = int(s)
    return f"{s // 60} min" if s < 5400 else f"{s / 3600:.1f} hours"


CLOCK_SKEW_S = 600   # a time further ahead than this is wrong, not fresh


def finite(v):
    return num(v) and math.isfinite(v)


def check_wind(path, now, day_only, day, default_tz):
    """(problem, station name): problem "" when fine, None when not checked now"""
    d = load(path) if os.path.exists(path) else None
    st = d.get("station") if d else None
    st = st if isinstance(st, dict) else {}
    name = st.get("name") if isinstance(st.get("name"), str) and st.get("name") else path
    if day_only:
        try:
            tz = ZoneInfo(st.get("timezone") if isinstance(st.get("timezone"), str) else default_tz)
        except Exception:
            tz = ZoneInfo(default_tz)
        lt = datetime.datetime.fromtimestamp(now, tz)
        m = lt.hour * 60 + lt.minute
        if not day[0] <= m < day[1]:
            return None, name   # outside fetch hours: not checked
    if not os.path.exists(path):
        return "wind.json is missing", name
    if d is None:
        return "wind.json can't be read", name
    t = d.get("obs_ts")
    if not finite(t):
        return "wind.json has no reading time", name
    if t > now + CLOCK_SKEW_S:
        return f"reading time is {ago(t - now)} in the future", name
    if not finite(d.get("speed_kn")):
        return "wind.json has no wind speed", name
    iv = d.get("report_interval_s")
    limit = max(1800, 2 * iv + 900) if finite(iv) else 1800
    age = now - t
    if age > limit:
        f = d.get("fetched")
        how = f"last fetched {ago(now - f)} ago" if finite(f) else "no fetch time"
        return f"last reading {ago(age)} old ({how})", name
    return "", name


def check_forecast(path, now):
    if not os.path.exists(path):
        return "forecast.json is missing"
    d = load(path)
    if d is None:
        return "forecast.json can't be read"
    try:
        u = datetime.datetime.strptime(d.get("updated", ""), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return "forecast.json has no update time"
    if u > now + CLOCK_SKEW_S:
        return f"forecast update time is {ago(u - now)} in the future"
    if now - u > FORECAST_OLD_S:
        return f"forecast last updated {ago(now - u)} ago"
    t, w = d.get("time"), d.get("wind")
    if not (isinstance(t, list) and isinstance(w, list) and
            any(isinstance(x, str) and finite(y) for x, y in zip(t, w))):
        return "forecast.json has no forecast wind"
    return ""


def send(to, subject, body, dry_run, sendmail="/usr/sbin/sendmail"):
    msg = (f"From: wstracker wind watchdog <{FROM}>\nTo: {to}\nSubject: {subject}\n"
           f"Date: {email.utils.formatdate(localtime=True)}\n\n{body}\n")
    if dry_run:
        print(msg)
        return True
    try:
        p = subprocess.run([sendmail, "-t", "-f", FROM], input=msg.encode(),
                           capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"wind_watchdog: sendmail: {e}", file=sys.stderr)
        return False
    if p.returncode != 0:
        print(f"wind_watchdog: sendmail rc={p.returncode}: {p.stderr.decode(errors='replace')}", file=sys.stderr)
    return p.returncode == 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to", required=True, help="address to email")
    ap.add_argument("--html-dir", default=os.path.join(TRACKER, "html"))
    ap.add_argument("--state", default=os.path.join(TRACKER, "wind_watchdog_state.json"))
    ap.add_argument("--day-only", default="", help="comma-separated event ids fetched in daylight only")
    ap.add_argument("--day-start", default="05:30", help="local time their checks start (after the first fetch)")
    ap.add_argument("--day-end", default="21:00", help="local time their checks end")
    ap.add_argument("--tz", default="Australia/Sydney", help="timezone for a station that doesn't give one")
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent; don't send or save state")
    ap.add_argument("--test", action="store_true", help="send a test email and exit")
    ap.add_argument("--sendmail", default="/usr/sbin/sendmail", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.test:
        return 0 if send(args.to, "wstracker wind watchdog: test", "Test email from the wind watchdog.", args.dry_run, args.sendmail) else 1

    now = time.time()
    day_only = {x.strip() for x in args.day_only.split(",") if x.strip()}
    day = (hhmm(args.day_start), hhmm(args.day_end))
    st = load(args.state) or {}
    if "failing" not in st:   # first run, or the old format (failing feeds at the top level)
        st = {"failing": {k: v for k, v in st.items() if isinstance(v, dict)}, "known": [], "pending": []}
    failing, pending = st["failing"], st["pending"]

    # feeds: the files there now, and any seen before (a vanished file is a failure until
    # its event directory goes)
    feeds = {f"{os.path.basename(os.path.dirname(p))}/{os.path.basename(p)[:-5]}"
             for pat in ("wind.json", "forecast.json") for p in glob.glob(os.path.join(args.html_dir, "*", pat))}
    feeds |= set(st.get("known") or []) | set(failing)
    known = []
    for key in sorted(feeds):
        eid, kind = key.split("/", 1)
        if kind not in ("wind", "forecast") or not os.path.isdir(os.path.join(args.html_dir, eid)):
            failing.pop(key, None)   # event removed
            continue
        known.append(key)
        path = os.path.join(args.html_dir, eid, f"{kind}.json")
        try:
            if kind == "wind":
                problem, name = check_wind(path, now, eid in day_only, day, args.tz)
                what = f"event {eid} wind ({name})"
            else:
                problem, what = check_forecast(path, now), f"event {eid} ECMWF forecast"
        except Exception as e:   # a bad file is reported, not a reason to stop checking the rest
            problem, what = f"can't check it: {e!r}", f"event {eid} {kind}"
        if problem is None:
            continue   # not checked now: keep the state as it was
        was = failing.get(key)
        if problem and not was:
            failing[key] = {"since": int(now), "problem": problem}
            pending.append({"kind": "fail", "text": f"{what}: {problem}"})
        elif not problem and was:
            since = time.strftime("%a %H:%M", time.localtime(was.get("since", now)))
            del failing[key]
            pending.append({"kind": "recover", "text": f"{what}: updating again (failing since {since})"})
    st["known"] = known

    if args.dry_run:
        for p in pending:
            print(f"{p['kind']}: {p['text']}")
        return 0
    # save the changes before sending, so a send that fails is retried and a state file
    # that can't be written doesn't mean the same email every run
    try:
        atomic_write(args.state, st)
    except OSError as e:
        print(f"wind_watchdog: can't save {args.state}: {e}", file=sys.stderr)
        return 1
    if not pending:
        return 0
    failed = [p["text"] for p in pending if p["kind"] == "fail"]
    recovered = [p["text"] for p in pending if p["kind"] == "recover"]
    subject = "wstracker: " + ("wind/forecast not updating" if failed else "wind/forecast recovered")
    body = "\n".join(
        (["Not updating:"] + [f"  {x}" for x in failed] + [""] if failed else []) +
        (["Recovered:"] + [f"  {x}" for x in recovered] + [""] if recovered else []) +
        ["Logs are in ~/tracker on the server (wu_wind.log, parkdale_wind.log, lbg_wind.log, ecmwf_forecast.log)."])
    if not send(args.to, subject, body, False, args.sendmail):
        return 1   # still pending: sent next run
    st["pending"] = []
    try:
        atomic_write(args.state, st)
    except OSError as e:
        print(f"wind_watchdog: can't save {args.state}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
