#!/usr/bin/env python3
"""GPS puppet: fake the GPS position and compass of a Chrome window, for demonstrating the
tracker's pages (e.g. Mark Laying) in a sailing area from home.

It starts Chrome (its own profile, a phone-sized window) on the page given, and serves a map on
http://127.0.0.1:8790/ with a boat to drag (position) and turn (compass heading). Every page in
that Chrome window gets the boat's position and heading through DevTools, as the Sensors panel
would, so the pages need no changes.

    scripts/gps_puppet.py https://wstracker.org/parkdale/marks.html
"""

import argparse
import asyncio
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

import websockets

HERE = Path(__file__).resolve().parent
WMM_JS = HERE.parent / 'WebUI' / 'js' / 'wmm.js'

# what the puppet page last sent: position, true heading, magnetic heading, speed (m/s), course
state = {'lat': None, 'lon': None, 'heading': 0.0, 'mag': 0.0, 'speed': 0.0, 'cog': None, 'ts': 0}
state_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body: bytes, ctype: str, status=200):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ('/', '/index.html'):
            self._send((HERE / 'gps_puppet.html').read_bytes(), 'text/html; charset=utf-8')
        elif self.path == '/wmm.js':
            self._send(WMM_JS.read_bytes(), 'application/javascript')
        elif self.path == '/config':
            self._send(json.dumps({'api': self.server.api, 'eid': self.server.eid}).encode(), 'application/json')
        elif re.fullmatch(r'/proxy/(api/events|\d+/course\.json)', self.path):
            # the event list and courses, read from the tracker server for the map
            try:
                with urllib.request.urlopen(self.server.api + self.path[len('/proxy'):], timeout=10) as r:
                    self._send(r.read(), 'application/json')
            except Exception as e:
                self._send(json.dumps({'error': str(e)}).encode(), 'application/json', 502)
        elif self.path == '/state':
            with state_lock:
                self._send(json.dumps(state).encode(), 'application/json')
        else:
            self._send(b'not found', 'text/plain', 404)

    def do_POST(self):
        if self.path != '/state':
            return self._send(b'not found', 'text/plain', 404)
        try:
            d = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            lat, lon = float(d['lat']), float(d['lon'])
            if not (abs(lat) <= 90 and abs(lon) <= 180):
                raise ValueError
            with state_lock:
                state.update(lat=lat, lon=lon, heading=float(d.get('heading', 0)) % 360,
                             mag=float(d.get('mag', d.get('heading', 0))) % 360,
                             speed=max(0.0, float(d.get('speed', 0))),
                             cog=None if d.get('cog') is None else float(d['cog']) % 360, ts=time.time())
        except (ValueError, KeyError, TypeError):
            return self._send(b'{"error": "bad state"}', 'application/json', 400)
        self._send(b'{}', 'application/json')


def quaternion_z(deg):
    """phone flat, screen up, rotated deg about the vertical"""
    h = math.radians(deg) / 2
    return {'x': 0.0, 'y': 0.0, 'z': math.sin(h), 'w': math.cos(h)}


class Page:
    """DevTools connection to one page of the puppet Chrome"""

    def __init__(self, target):
        self.id = target['id']
        self.url = target.get('url', '')
        self.ws_url = target['webSocketDebuggerUrl']
        self.ws = None
        self.n = 0
        self.geo_extra = True       # Chrome takes speed/heading in the geolocation override
        self.sensors = True         # Emulation sensor overrides available

    async def cmd(self, method, **params):
        self.n += 1
        i = self.n
        await self.ws.send(json.dumps({'id': i, 'method': method, 'params': params}))
        while True:
            r = json.loads(await asyncio.wait_for(self.ws.recv(), 5))
            if r.get('id') == i:
                if 'error' in r:
                    raise RuntimeError(r['error'].get('message', 'error'))
                return r.get('result', {})

    async def start(self):
        self.ws = await websockets.connect(self.ws_url, max_size=10_000_000)
        try:
            for t in ('absolute-orientation', 'relative-orientation'):
                await self.cmd('Emulation.setSensorOverrideEnabled', enabled=True, type=t)
        except RuntimeError:
            self.sensors = False

    async def push(self, s):
        geo = {'latitude': s['lat'], 'longitude': s['lon'], 'accuracy': 3}
        if self.geo_extra:
            extra = dict(geo, speed=s['speed'])
            if s['cog'] is not None and s['speed'] > 0.2:
                extra['heading'] = s['cog']
            try:
                await self.cmd('Emulation.setGeolocationOverride', **extra)
            except RuntimeError:
                self.geo_extra = False
        if not self.geo_extra:
            await self.cmd('Emulation.setGeolocationOverride', **geo)
        # the compass: a phone lying flat, top edge pointing at the magnetic heading
        # (alpha = 360 - heading for a flat phone)
        alpha = (360 - s['mag']) % 360
        if self.sensors:
            q = quaternion_z(alpha)
            for t in ('absolute-orientation', 'relative-orientation'):
                await self.cmd('Emulation.setSensorOverrideReadings', type=t, reading={'quaternion': q})
        else:
            await self.cmd('DeviceOrientation.setDeviceOrientationOverride', alpha=alpha, beta=0, gamma=0)


async def drive(port, interval):
    """keep every page of the puppet Chrome on the boat's position and heading"""
    pages: dict[str, Page] = {}
    origins = set()
    browser_ws = None
    while True:
        try:
            targets = json.load(urllib.request.urlopen(f'http://127.0.0.1:{port}/json', timeout=2))
            if browser_ws is None:
                ver = json.load(urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version', timeout=2))
                browser_ws = await websockets.connect(ver['webSocketDebuggerUrl'], max_size=10_000_000)
        except Exception:
            await asyncio.sleep(1)
            continue
        live = {t['id'] for t in targets if t.get('type') == 'page'}
        for pid in list(pages):
            if pid not in live:
                del pages[pid]
        for t in targets:
            if t.get('type') != 'page' or t['id'] in pages or 'webSocketDebuggerUrl' not in t:
                continue
            p = Page(t)
            try:
                await p.start()
                pages[p.id] = p
                print(f'puppet: driving {p.url}')
            except Exception as e:
                print(f'puppet: couldn\'t attach to {t.get("url")}: {e}')
            # no permission prompts for location or motion sensors on the page's site
            origin = '/'.join(t.get('url', '').split('/')[:3])
            if origin.startswith('http') and origin not in origins:
                origins.add(origin)
                try:
                    await browser_ws.send(json.dumps({'id': 1, 'method': 'Browser.grantPermissions', 'params': {
                        'origin': origin, 'permissions': ['geolocation', 'sensors']}}))
                    await asyncio.wait_for(browser_ws.recv(), 5)
                except Exception:
                    pass
        with state_lock:
            s = dict(state)
        if s['lat'] is not None:
            for pid, p in list(pages.items()):
                try:
                    await p.push(s)
                except Exception:
                    del pages[pid]      # closed or navigating: attached again next time round
        await asyncio.sleep(interval)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('url', nargs='?', default='https://wstracker.org/', help='page to open in the puppet Chrome')
    ap.add_argument('--port', type=int, default=8790, help='port of the puppet map (default 8790)')
    ap.add_argument('--debug-port', type=int, default=9333, help="Chrome's DevTools port (default 9333)")
    ap.add_argument('--size', default='430,900', help='Chrome window size (default 430,900: a phone)')
    ap.add_argument('--app', action='store_true', help='open the page as an app window (no tabs or address bar)')
    ap.add_argument('--no-chrome', action='store_true', help="don't start Chrome (one already running on --debug-port)")
    ap.add_argument('--api', default='https://wstracker.org', help='tracker server for events and courses on the map')
    ap.add_argument('--eid', type=int, default=None, help='event to start at (its home location and course)')
    ap.add_argument('--interval', type=float, default=0.5, help='seconds between updates to Chrome (default 0.5)')
    args = ap.parse_args()

    httpd = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    httpd.api, httpd.eid = args.api.rstrip('/'), args.eid
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f'puppet: map on http://127.0.0.1:{args.port}/')

    chrome = None
    if not args.no_chrome:
        profile = Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache')) / 'gps-puppet-chrome'
        cmd = ['google-chrome', f'--remote-debugging-port={args.debug_port}', f'--user-data-dir={profile}',
               f'--window-size={args.size}', '--no-first-run', '--no-default-browser-check']
        cmd += [f'--app={args.url}'] if args.app else [args.url]
        chrome = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f'puppet: Chrome on {args.url} (profile {profile})')
    try:
        asyncio.run(drive(args.debug_port, args.interval))
    except KeyboardInterrupt:
        pass
    finally:
        if chrome:
            chrome.terminate()


if __name__ == '__main__':
    main()
