#!/usr/bin/env python3
"""
Hourly ECMWF forecast (IFS 0.25°, via Open-Meteo) for an event's wind page (WebUI/wind.html).

Writes <output> (e.g. html/<eid>/forecast.json):
  {"updated": ISO UTC, "model": "ECMWF IFS 0.25°", "tz": ..., "lat": ..., "lon": ...,
   "source": Open-Meteo API URL for the same forecast,
   "time": ["YYYY-MM-DDTHH:MM", ...]   event-local wall clock, hourly from yesterday,
   "wind": [kn], "gust": [kn], "dir": [° from], "temp": [°C], "precip": [mm], "code": [WMO], "day": [0/1]}

The position is --lat/--lon, else the station in --wind-json (the event's wind.json).
ECMWF runs every 6 hours, so hourly is plenty.

Examples:
  python3 scripts/ecmwf_forecast.py --lat -33.0175 --lon 151.5977 --tz Australia/Sydney
  python3 scripts/ecmwf_forecast.py --wind-json html/13/wind.json --tz Australia/Sydney -o html/13/forecast.json
"""

import argparse
import datetime
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from parkdale_wind import atomic_write  # noqa: E402

API = "https://api.open-meteo.com/v1/forecast"
MODEL = "ecmwf_ifs025"
VARS = {
    "wind": "wind_speed_10m",
    "gust": "wind_gusts_10m",
    "dir": "wind_direction_10m",
    "temp": "temperature_2m",
    "precip": "precipitation",
    "code": "weather_code",
    "day": "is_day",
}
INTS = ("dir", "code", "day")


def query(lat, lon, tz, days):
    return {
        "latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}",
        "hourly": ",".join(VARS.values()), "models": MODEL,
        "timezone": tz, "forecast_days": days, "past_days": 1, "wind_speed_unit": "kn",
    }


def fetch(params, timeout, tries=3):
    url = f"{API}?{urllib.parse.urlencode(params)}"
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "windsurfer-tracker forecast fetch"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.load(r)
            if not isinstance(d.get("hourly"), dict):
                raise ValueError("no hourly data")
            return d["hourly"]
        except Exception as e:
            err = e
            if i + 1 < tries:
                time.sleep(10)
    raise RuntimeError(f"Open-Meteo: {err}")


def clean(v, as_int):
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        return None
    return int(round(v)) if as_int else round(v, 1)


def build(hourly, lat, lon, tz, params):
    times = hourly.get("time") or []
    out = {"updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "model": "ECMWF IFS 0.25°", "tz": tz, "lat": lat, "lon": lon,
           "source": f"{API}?{urllib.parse.urlencode(params)}", "time": times}
    for short, var in VARS.items():
        vals = hourly.get(var) or []
        out[short] = [clean(vals[i] if i < len(vals) else None, short in INTS) for i in range(len(times))]
    if not times or not any(v is not None for v in out["wind"]):
        raise RuntimeError("Open-Meteo: no ECMWF wind in the forecast")
    return out


def station_pos(path):
    with open(path) as f:
        st = (json.load(f) or {}).get("station") or {}
    lat, lon = st.get("lat"), st.get("lon")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        raise RuntimeError(f"{path}: no station position")
    return float(lat), float(lon)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--wind-json", help="take the position from this wind.json's station")
    ap.add_argument("--tz", required=True, help="event timezone (the times are its wall clock)")
    ap.add_argument("--days", type=int, default=8, help="forecast days, today included")
    ap.add_argument("--output", "-o", help="write JSON atomically to this file (default: print a summary)")
    ap.add_argument("--timeout", type=float, default=30)
    args = ap.parse_args()
    try:
        if args.lat is not None and args.lon is not None:
            lat, lon = args.lat, args.lon
        elif args.wind_json:
            lat, lon = station_pos(args.wind_json)
        else:
            ap.error("give --lat and --lon, or --wind-json")
        params = query(lat, lon, args.tz, args.days)
        f = build(fetch(params, args.timeout), lat, lon, args.tz, params)
    except Exception as e:
        print(f"ecmwf_forecast: {e}", file=sys.stderr)
        return 1
    if args.output:
        atomic_write(args.output, f)
    else:
        n = sum(v is not None for v in f["wind"])
        print(f"{f['model']} at {lat:.4f},{lon:.4f}: {n} hours {f['time'][0]} .. {f['time'][-1]}")
        now = datetime.datetime.now(ZoneInfo(args.tz)).strftime("%Y-%m-%dT%H")   # the times are the event's wall clock
        i = next((i for i, t in enumerate(f["time"]) if t >= now), 0)
        print(f"  {f['time'][i]}: wind {f['wind'][i]} kn gust {f['gust'][i]} from {f['dir'][i]}° temp {f['temp'][i]}°C")
    return 0


if __name__ == "__main__":
    sys.exit(main())
