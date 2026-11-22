#!/usr/bin/env python3
"""
Live wind for Lake Burley Griffin (Canberra Yacht Club station) from the lbgweather.au
logs on this machine, written in the same wind.json / daily history format as
parkdale_wind.py so the tracker pages show it the same way.

The lbgweather logger appends one row a minute to <root>/wind_logs/YYYY/MM/DD.csv
(local time: timestamp,wind_kt,wind_avg_kt,wind_dir,wind_gust_kt,temp_c,humidity) and
writes <root>/status.json with the station's own observation time (last_obs_epoch). The
CSV timestamp is the fetch time, so a row repeats until the station reports again.

Examples:
  python3 scripts/lbg_wind.py                                   # print summary
  python3 scripts/lbg_wind.py -o wind.json --history-dir logs   # for cron
"""

import argparse
import csv
import datetime
import json
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from parkdale_wind import COMPASS, KNOTS_TO_MS, atomic_write, append_history, history_file  # noqa: E402

DEFAULT_ROOT = "/home/lbgweather/wind"
TZ = "Australia/Sydney"
STATION = {"name": "Canberra Yacht Club", "lat": -35.30, "lon": 149.10,
           "timezone": TZ, "model": "cyc1"}
URL = "https://lbgweather.au/"
# status.json's observation time is only trusted for the newest row if both were
# written within this long of each other (else the logger and status disagree)
STATUS_MATCH_S = 180


def to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def day_rows(root, day):
    path = os.path.join(root, "wind_logs", day.strftime("%Y/%m/%d") + ".csv")
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def fetch_wind(root):
    tz = ZoneInfo(TZ)
    now = datetime.datetime.now(datetime.timezone.utc)
    today = now.astimezone(tz).date()
    rows = day_rows(root, today)
    if not rows:  # just after midnight, before today's first row
        rows = day_rows(root, today - datetime.timedelta(days=1))
    rows = [r for r in rows if to_float(r.get("wind_kt")) is not None and to_float(r.get("wind_dir")) is not None]
    if not rows:
        raise RuntimeError("no wind rows in the lbgweather log")
    last = rows[-1]
    row_t = datetime.datetime.strptime(last["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)

    obs = row_t
    try:
        with open(os.path.join(root, "status.json")) as f:
            st = json.load(f)
        lo, wr = st.get("last_obs_epoch"), st.get("written_at_epoch")
        if (isinstance(lo, (int, float)) and isinstance(wr, (int, float))
                and abs(wr - row_t.timestamp()) <= STATUS_MATCH_S and lo <= row_t.timestamp() + 60):
            obs = datetime.datetime.fromtimestamp(lo, tz)
    except (OSError, ValueError):
        pass

    speed = round(to_float(last["wind_kt"]), 2)
    gust = to_float(last.get("wind_gust_kt"))
    gust = round(gust, 2) if gust is not None else None
    d = to_float(last["wind_dir"]) % 360
    todays = [r for r in rows if r["timestamp"].startswith(today.isoformat())]
    mx = lambda k: max((v for v in (to_float(r.get(k)) for r in todays) if v is not None), default=None)

    return {
        "station": dict(STATION),
        "fetched": int(now.timestamp()),
        "obs_ts": int(obs.timestamp()),
        "obs_local": obs.isoformat(),
        "age_s": int((now - obs).total_seconds()),
        "speed_kn": speed,
        "gust_kn": gust,
        "speed_ms": round(speed * KNOTS_TO_MS, 2),
        "gust_ms": round(gust * KNOTS_TO_MS, 2) if gust is not None else None,
        "dir_deg": d,
        "dir_avg10m_deg": None,
        "dir_compass": COMPASS[int(d / 22.5 + 0.5) % 16],
        "max_daily_speed_kn": mx("wind_kt"),
        "max_daily_gust_kn": mx("wind_gust_kt"),
        "source_units": "knots",
        "url": URL,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=DEFAULT_ROOT, help="lbgweather site root")
    ap.add_argument("--json", action="store_true", help="print JSON to stdout")
    ap.add_argument("--output", "-o", help="write JSON atomically to this file")
    ap.add_argument("--history-dir", help="append to a daily YYYY_MM_DD_wind.jsonl in this directory")
    ap.add_argument("--tz", help="timezone the daily files are dated in (default the station's)")
    args = ap.parse_args()

    try:
        w = fetch_wind(args.root)
    except Exception as e:
        print(f"lbg_wind: {e}", file=sys.stderr)
        return 1
    if args.output:
        atomic_write(args.output, w)
    if args.history_dir:
        append_history(history_file(args.history_dir, w, args.tz), w)
    if args.json:
        print(json.dumps(w, indent=1))
    elif not args.output and not args.history_dir:
        print(f"{w['station']['name']}  obs {w['obs_local']} (age {w['age_s']}s)")
        print(f"  wind {w['speed_kn']} kn  gust {w['gust_kn']} kn  from {w['dir_deg']:.0f}° {w['dir_compass']}")
        print(f"  daily max {w['max_daily_speed_kn']} kn, gust {w['max_daily_gust_kn']} kn")
    return 0


if __name__ == "__main__":
    sys.exit(main())
