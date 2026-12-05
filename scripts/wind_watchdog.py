#!/usr/bin/env python3
"""
Email an alert when an event's live wind or ECMWF forecast stops updating, and again
when it recovers (one email per change, no repeats).

Checks every <html-dir>/<eid>/wind.json and forecast.json:
  wind.json      the reading (obs_ts) is older than max(30 min, 2 x report_interval_s + 15 min),
                 or the file is missing a reading or can't be read
  forecast.json  "updated" is more than 8 hours old (ECMWF runs every 6 hours)
Events in --day-only are fetched in daylight only (e.g. the Weather Underground crons):
their wind is only checked from --day-start to --day-end in the station's timezone.
State is kept in --state so each problem is reported once.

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


def check_wind(path, now, day_only, day, default_tz):
    """(key, problem or None, station name); problem None also when not checked now"""
    d = load(path)
    st = (d or {}).get("station") or {}
    name = st.get("name") or path
    if day_only:
        try:
            tz = ZoneInfo(st.get("timezone") or default_tz)
        except Exception:
            tz = ZoneInfo(default_tz)
        lt = datetime.datetime.fromtimestamp(now, tz)
        m = lt.hour * 60 + lt.minute
        if not day[0] <= m < day[1]:
            return None, name   # outside fetch hours: not checked
    if d is None:
        return "wind.json is missing or can't be read", name
    t = d.get("obs_ts")
    if not num(t):
        return "wind.json has no reading time", name
    iv = d.get("report_interval_s")
    limit = max(1800, 2 * iv + 900) if num(iv) else 1800
    age = now - t
    if age > limit:
        f = d.get("fetched")
        how = f"last fetched {ago(now - f)} ago" if num(f) else "no fetch time"
        return f"last reading {ago(age)} old ({how})", name
    return "", name


def check_forecast(path, now):
    d = load(path)
    if d is None:
        return "forecast.json is missing or can't be read"
    try:
        u = datetime.datetime.strptime(d.get("updated", ""), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return "forecast.json has no update time"
    if now - u > FORECAST_OLD_S:
        return f"forecast last updated {ago(now - u)} ago"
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
    state = load(args.state) or {}
    seen, changes = set(), []

    for path in sorted(glob.glob(os.path.join(args.html_dir, "*", "wind.json"))):
        eid = os.path.basename(os.path.dirname(path))
        key = f"{eid}/wind"
        seen.add(key)
        problem, name = check_wind(path, now, eid in day_only, day, args.tz)
        if problem is None:
            continue   # not checked now: keep the state as it was
        changes.append((key, f"event {eid} wind ({name})", problem))

    for path in sorted(glob.glob(os.path.join(args.html_dir, "*", "forecast.json"))):
        eid = os.path.basename(os.path.dirname(path))
        key = f"{eid}/forecast"
        seen.add(key)
        changes.append((key, f"event {eid} ECMWF forecast", check_forecast(path, now)))

    failed, recovered = [], []
    for key, what, problem in changes:
        was = state.get(key)
        if problem and not was:
            failed.append(f"{what}: {problem}")
            state[key] = {"since": int(now), "problem": problem}
        elif not problem and was:
            recovered.append(f"{what}: updating again (failing since "
                             f"{time.strftime('%a %H:%M', time.localtime(was.get('since', now)))})")
            del state[key]
    for key in [k for k in state if k not in seen]:
        del state[key]   # file gone (event removed)

    ok = True
    if failed or recovered:
        subject = "wstracker: " + ("wind/forecast not updating" if failed else "wind/forecast recovered")
        body = "\n".join(
            (["Not updating:"] + [f"  {x}" for x in failed] + [""] if failed else []) +
            (["Recovered:"] + [f"  {x}" for x in recovered] + [""] if recovered else []) +
            ["Logs are in ~/tracker on the server (wu_wind.log, parkdale_wind.log, lbg_wind.log, ecmwf_forecast.log)."])
        ok = send(args.to, subject, body, args.dry_run, args.sendmail)
    if not args.dry_run and ok:
        atomic_write(args.state, state)   # unsent changes are retried next run
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
