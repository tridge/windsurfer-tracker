#!/usr/bin/env python3
"""
Live wind from a Weather Underground personal weather station, written in the same
wind.json / daily history format as parkdale_wind.py so the tracker pages show it
the same way.

Uses the WU PWS API (api.weather.com/v2/pws/observations/current), which needs an API
key from a WU account with an uploading station; the key is read from a file. The free
key allows 1500 calls a day, so run it no more than every minute (every 2 is safer).
Today's maximums come from the daily history file, so use --history-dir for them.

Examples:
  python3 scripts/wu_wind.py --key-file ~/tracker/wu_api_key                 # Toronto NSW
  python3 scripts/wu_wind.py --key-file KEY -o wind.json --history-dir logs   # for cron
  python3 scripts/wu_wind.py --key-file KEY --station IXXXX --tz Australia/Sydney
"""

import argparse
import datetime
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from parkdale_wind import COMPASS, KNOTS_TO_MS, atomic_write, append_history, history_file  # noqa: E402

DEFAULT_STATION = "INEWCA767"   # "Tronna1", Toronto NSW, next to Toronto Amateur Sailing Club
DEFAULT_NAME = "Toronto"          # shown for the default station; others show their WU neighbourhood
DEFAULT_TZ = "Australia/Sydney"
KMH_TO_KNOTS = 0.539957
REPORT_INTERVAL_S = 120         # how often the cron fetches; the pages call a reading old after this + 15 min


def to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch(station, key, timeout):
    q = urllib.parse.urlencode({"stationId": station, "format": "json", "units": "m",
                                "numericPrecision": "decimal", "apiKey": key})
    req = urllib.request.Request(f"https://api.weather.com/v2/pws/observations/current?{q}",
                                 headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status == 204:
                raise RuntimeError(f"{station}: no recent observation")
            obs = json.load(r).get("observations") or []
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{station}: HTTP {e.code}") from None   # the URL holds the key: don't print it
    if not obs:
        raise RuntimeError(f"{station}: no observations")
    return obs[0]


def finite(v):
    """v as a finite float, else None (huge JSON integers included)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        v = float(v)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None


def todays_max(path, day, tz, extra=()):
    """max speed and gust over the history file's records and the {t, s, g} records in
    extra, for local date `day` (None if none). Bad lines and values are skipped."""
    recs = list(extra)
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    recs.append(r)
    except OSError:
        pass
    ms = mg = None
    for r in recs:
        try:
            if datetime.datetime.fromtimestamp(r["t"], tz).date() != day:
                continue
        except (TypeError, KeyError, ValueError, OverflowError, OSError):
            continue
        s, g = finite(r.get("s")), finite(r.get("g"))
        if s is not None:
            ms = s if ms is None else max(ms, s)
        if g is not None:
            mg = g if mg is None else max(mg, g)
    return ms, mg


def fetch_wind(station, key, tzname, name, timeout=20):
    o = fetch(station, key, timeout)
    m = o.get("metric") or {}
    kmh, gkmh, d = to_float(m.get("windSpeed")), to_float(m.get("windGust")), to_float(o.get("winddir"))
    t = o.get("epoch")
    if kmh is None or not isinstance(t, (int, float)):
        raise RuntimeError(f"{station}: no wind in the observation")
    if kmh <= 0:
        d = None   # calm: the vane's direction means nothing
    tz = ZoneInfo(tzname)
    now = datetime.datetime.now(datetime.timezone.utc)
    obs = datetime.datetime.fromtimestamp(t, tz)
    speed = round(kmh * KMH_TO_KNOTS, 2)
    gust = round(gkmh * KMH_TO_KNOTS, 2) if gkmh is not None else None
    if d is not None:
        d %= 360
    return {
        "station": {"name": name or f"{o.get('neighborhood') or station} (WU {station})", "lat": to_float(o.get("lat")), "lon": to_float(o.get("lon")),
                    "timezone": tzname, "model": f"wu-{station}"},
        "fetched": int(now.timestamp()),
        "obs_ts": int(t),
        "obs_local": obs.isoformat(),
        "age_s": int(now.timestamp() - t),
        "speed_kn": speed,
        "gust_kn": gust,
        "speed_ms": round(speed * KNOTS_TO_MS, 2),
        "gust_ms": round(gust * KNOTS_TO_MS, 2) if gust is not None else None,
        "dir_deg": d,
        "dir_avg10m_deg": None,
        "dir_compass": None if d is None else COMPASS[int(d / 22.5 + 0.5) % 16],
        "max_daily_speed_kn": None,
        "max_daily_gust_kn": None,
        "source_units": "km/h",
        "report_interval_s": REPORT_INTERVAL_S,
        "url": f"https://www.wunderground.com/dashboard/pws/{station}",
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--station", default=DEFAULT_STATION, help="WU station ID")
    ap.add_argument("--name", help="station name shown on the pages (default: from WU)")
    ap.add_argument("--key-file", required=True, help="file holding the WU API key")
    ap.add_argument("--json", action="store_true", help="print JSON to stdout")
    ap.add_argument("--output", "-o", help="write JSON atomically to this file")
    ap.add_argument("--history-dir", help="append to a daily YYYY_MM_DD_wind.jsonl in this directory")
    ap.add_argument("--tz", default=DEFAULT_TZ, help="station/event timezone (daily files are dated in it)")
    ap.add_argument("--timeout", type=float, default=20, help="HTTP timeout (s)")
    args = ap.parse_args()

    try:
        with open(os.path.expanduser(args.key_file)) as f:
            key = f.read().strip()
        name = args.name or (f"{DEFAULT_NAME} (WU {DEFAULT_STATION})" if args.station == DEFAULT_STATION else None)
        w = fetch_wind(args.station, key, args.tz, name, args.timeout)
    except Exception as e:
        print(f"wu_wind: {e}", file=sys.stderr)
        return 1
    if args.history_dir:
        append_history(history_file(args.history_dir, w, args.tz), w)
        # maxima for the event's current day, from today's history file (this reading is in it if it's today's)
        tz = ZoneInfo(args.tz)
        today = datetime.datetime.fromtimestamp(w["fetched"], tz).date()
        w["max_daily_speed_kn"], w["max_daily_gust_kn"] = todays_max(
            os.path.join(args.history_dir, today.strftime("%Y_%m_%d") + "_wind.jsonl"), today, tz,
            ({"t": w["obs_ts"], "s": w["speed_kn"], "g": w["gust_kn"]},))
    if args.output:
        atomic_write(args.output, w)
    if args.json:
        print(json.dumps(w, indent=1))
    elif not args.output and not args.history_dir:
        print(f"{w['station']['name']}  obs {w['obs_local']} (age {w['age_s']}s)")
        frm = "no direction" if w["dir_deg"] is None else f"from {w['dir_deg']:.0f}° {w['dir_compass']}"
        print(f"  wind {w['speed_kn']} kn  gust {w['gust_kn']} kn  {frm}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
