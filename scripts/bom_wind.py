#!/usr/bin/env python3
"""
Live wind from a Bureau of Meteorology observation station, written in the same
wind.json / daily history format as parkdale_wind.py so the tracker pages show it
the same way.

BOM publishes each station's last ~72 hours of observations as JSON at
https://www.bom.gov.au/fwo/<product>/<product>.<wmo>.json (no key needed). Readings
are usually every 30 minutes, with the direction as a 16-point compass word.

Examples:
  python3 scripts/bom_wind.py                                   # Lake Macquarie - Cooranbong
  python3 scripts/bom_wind.py -o wind.json --history-dir logs   # for cron
  python3 scripts/bom_wind.py --product IDN60801 --wmo 94768    # another station
"""

import argparse
import datetime
import json
import os
import sys
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from parkdale_wind import COMPASS, KNOTS_TO_MS, atomic_write, append_history, history_file  # noqa: E402

# Lake Macquarie - Cooranbong AWS, nearest BOM station to Toronto NSW
DEFAULT_PRODUCT = "IDN60701"
DEFAULT_WMO = "95767"
DEFAULT_TZ = "Australia/Sydney"
# BOM observations are usually half-hourly; the pages treat a reading as old after this + 15 min
REPORT_INTERVAL_S = 1800


def to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def compass_deg(word):
    """16-point compass word to degrees, None for CALM/VRB/unknown."""
    try:
        return COMPASS.index(str(word).strip().upper()) * 22.5
    except ValueError:
        return None


def fetch(product, wmo, timeout):
    url = f"https://www.bom.gov.au/fwo/{product}/{product}.{wmo}.json"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["observations"]


def obs_time(rec):
    t = rec.get("aifstime_utc")
    try:
        return datetime.datetime.strptime(t, "%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def fetch_wind(product, wmo, tzname, timeout=20):
    obs = fetch(product, wmo, timeout)
    tz = ZoneInfo(tzname)
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = [r for r in obs.get("data", []) if obs_time(r) and to_float(r.get("wind_spd_kt")) is not None]
    if not rows:
        raise RuntimeError("no wind observations")
    rows.sort(key=obs_time, reverse=True)
    last = rows[0]
    t = obs_time(last)
    speed = to_float(last["wind_spd_kt"])
    gust = to_float(last.get("gust_kt"))
    d = compass_deg(last.get("wind_dir"))
    calm = d is None
    if calm:
        # no direction when calm: keep the last known one for the arrow, compass blank
        d = next((compass_deg(r.get("wind_dir")) for r in rows if compass_deg(r.get("wind_dir")) is not None), 0.0)
    today = t.astimezone(tz).date()
    todays = [r for r in rows if obs_time(r).astimezone(tz).date() == today]
    mx = lambda k: max((v for v in (to_float(r.get(k)) for r in todays) if v is not None), default=None)
    hdr = (obs.get("header") or [{}])[0]
    name = last.get("name") or hdr.get("name") or f"BOM {wmo}"
    return {
        "station": {"name": f"{name} (BOM)", "lat": to_float(last.get("lat")), "lon": to_float(last.get("lon")),
                    "timezone": tzname, "model": f"bom-{wmo}"},
        "fetched": int(now.timestamp()),
        "obs_ts": int(t.timestamp()),
        "obs_local": t.astimezone(tz).isoformat(),
        "age_s": int((now - t).total_seconds()),
        "speed_kn": speed,
        "gust_kn": gust,
        "speed_ms": round(speed * KNOTS_TO_MS, 2),
        "gust_ms": round(gust * KNOTS_TO_MS, 2) if gust is not None else None,
        "dir_deg": d,
        "dir_avg10m_deg": None,
        "dir_compass": "" if calm else COMPASS[int(d / 22.5 + 0.5) % 16],
        "max_daily_speed_kn": mx("wind_spd_kt"),
        "max_daily_gust_kn": mx("gust_kt"),
        "source_units": "knots",
        "report_interval_s": REPORT_INTERVAL_S,
        "url": f"https://www.bom.gov.au/products/{product}/{product}.{wmo}.shtml",
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--product", default=DEFAULT_PRODUCT, help="BOM observation product, e.g. IDN60701")
    ap.add_argument("--wmo", default=DEFAULT_WMO, help="station WMO number")
    ap.add_argument("--json", action="store_true", help="print JSON to stdout")
    ap.add_argument("--output", "-o", help="write JSON atomically to this file")
    ap.add_argument("--history-dir", help="append to a daily YYYY_MM_DD_wind.jsonl in this directory")
    ap.add_argument("--tz", default=DEFAULT_TZ, help="station/event timezone (daily files are dated in it)")
    ap.add_argument("--timeout", type=float, default=20, help="HTTP timeout (s)")
    args = ap.parse_args()

    try:
        w = fetch_wind(args.product, args.wmo, args.tz, args.timeout)
    except Exception as e:
        print(f"bom_wind: {e}", file=sys.stderr)
        return 1
    if args.output:
        atomic_write(args.output, w)
    if args.history_dir:
        append_history(history_file(args.history_dir, w, args.tz), w)
    if args.json:
        print(json.dumps(w, indent=1))
    elif not args.output and not args.history_dir:
        print(f"{w['station']['name']}  obs {w['obs_local']} (age {w['age_s']}s)")
        print(f"  wind {w['speed_kn']} kn  gust {w['gust_kn']} kn  from {w['dir_deg']:.0f}° {w['dir_compass'] or 'calm'}")
        print(f"  daily max {w['max_daily_speed_kn']} kn, gust {w['max_daily_gust_kn']} kn")
    return 0


if __name__ == "__main__":
    sys.exit(main())
