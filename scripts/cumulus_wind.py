#!/usr/bin/env python3
"""
Live wind from a weather station's Cumulus (v1) web pages, written in the same wind.json /
daily history format as parkdale_wind.py so the tracker pages show it the same way.

Cumulus uploads its "now" page (index.htm) every few minutes with the latest average wind,
gust and bearing, and "today" page (today.htm) with the day's highest gust and average.
The default is Mordialloc Sailing Club's Davis Vantage Pro2.

Examples:
  python3 scripts/cumulus_wind.py                                   # Mordialloc SC, print summary
  python3 scripts/cumulus_wind.py -o wind.json --history-dir logs   # for cron
  python3 scripts/cumulus_wind.py --base http://host/cumulus/ --name 'Some Club' --lat .. --lon ..
"""

import argparse
import datetime
import html
import json
import os
import re
import sys
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from parkdale_wind import COMPASS, KNOTS_TO_MS, TO_KNOTS, atomic_write, append_history, history_file  # noqa: E402

# Mordialloc Sailing Club
DEFAULT_BASE = "http://14.201.89.200:82/resources/cumulus/"
DEFAULT_PAGE = "http://14.201.89.200:82/resources/mscweather.html"
DEFAULT_NAME = "Mordialloc Sailing Club"
# the club at the mouth of Mordialloc Creek (its Cumulus setup gives 144°05'09"E, a degree west)
DEFAULT_LAT, DEFAULT_LON = -38.0106, 145.0858
DEFAULT_TZ = "Australia/Melbourne"
# Cumulus uploads every 5 minutes; the pages treat a reading as old after this + 15 min
REPORT_INTERVAL_S = 300

MONTHS = {m: i + 1 for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july",
                                          "august", "september", "october", "november", "december"])}


def page_text(url, timeout):
    """the page as text: tags to '|', entities decoded, whitespace squeezed"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    t = html.unescape(re.sub(r"<[^>]*>", "|", raw)).replace("\xa0", " ")
    return re.sub(r"\s*\|[\s|]*", "|", re.sub(r"[ \t\r\n]+", " ", t))


def speed_after(text, label):
    """the speed after a label, in knots: '|Wind Speed (avg)|4.3 kts|'"""
    m = re.search(re.escape(label) + r"\|\s*([-\d.]+)\s*([a-z/]+)", text, re.I)
    if not m:
        return None
    unit = m.group(2).lower()
    unit = {"kts": "knots", "kt": "knots", "kph": "km/h", "ms": "m/s"}.get(unit, unit)
    if unit not in TO_KNOTS:
        raise ValueError(f"unknown wind unit {m.group(2)!r}")
    return round(float(m.group(1)) * TO_KNOTS[unit], 1)


def hour24(hh, ampm):
    h = int(hh)
    if ampm:
        h = h % 12 + (12 if ampm.upper() == "PM" else 0)
    return h


def local_time(y, mo, d, h, mi, tz, now):
    """the moment of a local wall time; in the hour repeated when daylight saving ends, the
    occurrence that has happened (the later of the two), as a reading can't be from the future"""
    t0 = datetime.datetime(y, mo, d, h, mi, tzinfo=tz)
    t1 = t0.replace(fold=1)
    if t0.utcoffset() == t1.utcoffset():
        return t0
    # (compared in UTC: within one zone Python compares wall times, ignoring fold)
    utc = datetime.timezone.utc
    u0, u1 = t0.astimezone(utc), t1.astimezone(utc)
    past = [u for u in (u0, u1) if u <= now + datetime.timedelta(minutes=2)]
    return (max(past) if past else min(u0, u1)).astimezone(tz)


def obs_time(text, tz, now):
    """'Conditions at local time 13:50 on 14 December 2026' (or 1:50 PM)"""
    m = re.search(r"Conditions at local time (\d{1,2}):(\d{2})\s*([AP]M)? on (\d{1,2}) ([A-Za-z]+) (\d{4})", text, re.I)
    if not m:
        raise ValueError("no observation time on the page")
    hh, mm, ampm, dd, mon, yy = m.groups()
    if mon.lower() not in MONTHS:
        raise ValueError(f"unknown month {mon!r}")
    return local_time(int(yy), MONTHS[mon.lower()], int(dd), hour24(hh, ampm), int(mm), tz, now)


def page_dates(text):
    """the dates a 'Page updated 14/12/2026 2:05:00 PM' line could mean (day/month or month/day)"""
    m = re.search(r"Page updated (\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", text)
    if not m:
        return set()
    a, b, y = (int(x) for x in m.groups())
    out = set()
    for d, mo in ((a, b), (b, a)):
        try:
            out.add(datetime.date(y, mo, d))
        except ValueError:
            pass
    return out


def fetch_wind(base, tzname, name, lat, lon, page, timeout=20):
    tz = ZoneInfo(tzname)
    now = datetime.datetime.now(datetime.timezone.utc)
    t = page_text(base + "index.htm", timeout)
    obs = obs_time(t, tz, now)
    speed = speed_after(t, "Wind Speed (avg)")
    gust = speed_after(t, "Wind Speed (gust)")
    if speed is None:
        raise RuntimeError("no wind speed on the page")
    m = re.search(r"Wind Bearing\|\s*(\d{1,3})\s*°", t)
    d = float(m.group(1)) % 360 if m else None
    if d is not None and speed == 0 and (gust or 0) == 0:
        d = None                                    # calm: no bearing
    max_gust = max_speed = None
    try:
        td = page_text(base + "today.htm", timeout)
        # only the maxima of the reading's own day (not yesterday's page just after midnight)
        if obs.date() in page_dates(td):
            max_gust = speed_after(td, "Highest Gust")
            max_speed = speed_after(td, "Highest Speed (10 minute average)")
    except Exception as e:
        print(f"cumulus_wind: today page: {e}", file=sys.stderr)
    return {
        "station": {"name": name, "lat": lat, "lon": lon, "timezone": tzname, "model": "cumulus"},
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
        "dir_compass": None if d is None else COMPASS[int(d / 22.5 + 0.5) % 16],
        "max_daily_speed_kn": max_speed,
        "max_daily_gust_kn": max_gust,
        "source_units": "knots",
        "report_interval_s": REPORT_INTERVAL_S,
        "url": page,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=DEFAULT_BASE, help="the station's Cumulus pages (ending in /)")
    ap.add_argument("--page", default=DEFAULT_PAGE, help="page to link to for the station")
    ap.add_argument("--name", default=DEFAULT_NAME, help="station name shown")
    ap.add_argument("--lat", type=float, default=DEFAULT_LAT, help="station latitude")
    ap.add_argument("--lon", type=float, default=DEFAULT_LON, help="station longitude")
    ap.add_argument("--json", action="store_true", help="print JSON to stdout")
    ap.add_argument("--output", "-o", help="write JSON atomically to this file")
    ap.add_argument("--history-dir", help="append to a daily YYYY_MM_DD_wind.jsonl in this directory")
    ap.add_argument("--tz", default=DEFAULT_TZ, help="station/event timezone (daily files are dated in it)")
    ap.add_argument("--timeout", type=float, default=20, help="HTTP timeout (s)")
    args = ap.parse_args()

    base = args.base if args.base.endswith("/") else args.base + "/"
    try:
        w = fetch_wind(base, args.tz, args.name, args.lat, args.lon, args.page, args.timeout)
    except Exception as e:
        print(f"cumulus_wind: {e}", file=sys.stderr)
        return 1
    if args.output:
        atomic_write(args.output, w)
    if args.history_dir:
        append_history(history_file(args.history_dir, w, args.tz), w)
    if args.json:
        print(json.dumps(w, indent=1))
    elif not args.output and not args.history_dir:
        print(f"{w['station']['name']}  obs {w['obs_local']} (age {w['age_s']}s)")
        frm = "no direction" if w["dir_deg"] is None else f"from {w['dir_deg']:.0f}° {w['dir_compass']}"
        print(f"  wind {w['speed_kn']} kn  gust {w['gust_kn']} kn  {frm}")
        print(f"  daily max {w['max_daily_speed_kn']} kn, gust {w['max_daily_gust_kn']} kn")
    return 0


if __name__ == "__main__":
    sys.exit(main())
