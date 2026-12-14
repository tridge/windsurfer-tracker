#!/usr/bin/env python3
"""GPS puppet: fake the GPS position and compass of a Chrome window, Android emulators and an
iOS Simulator, for demonstrating the tracker (e.g. Mark Laying) in a sailing area from home.

It serves a map on http://127.0.0.1:8790/ with a boat to drag (position) and turn (compass
heading), and keeps these following the boat:
  - Chrome: started with its own profile in a phone-sized window on the page given; every page
    in it gets the position and heading through DevTools, as the Sensors panel would
  - --android: every running Android emulator (adb devices), through its console: GPS fixes,
    and the accelerometer and magnetometer of a phone lying flat (so its compass works)
  - --ios HOST: the booted iOS Simulator on HOST (over ssh): position and speed. The Simulator
    has no compass, so no heading.

    scripts/gps_puppet.py https://wstracker.org/parkdale/marks.html
    scripts/gps_puppet.py --no-browser --android --ios mac2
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


def snapshot():
    with state_lock:
        return dict(state)


def offset(lat, lon, north_m, east_m):
    return (lat + north_m / 111320.0, lon + east_m / (111320.0 * max(0.01, math.cos(math.radians(lat)))))


VENV = Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache')) / 'gps-puppet' / 'venv'
SDK = Path(os.environ.get('ANDROID_HOME', Path.home() / 'Android' / 'Sdk'))


def emulator_api():
    """the Android emulator's gRPC API (grpcio, and Python code made from the SDK's
    emulator_controller.proto, kept beside the venv)"""
    import sys
    import grpc
    out = VENV.parent / 'proto'
    proto = SDK / 'emulator' / 'lib' / 'emulator_controller.proto'
    made = out / 'emulator_controller_pb2.py'
    if not made.exists() or made.stat().st_mtime < proto.stat().st_mtime:
        out.mkdir(parents=True, exist_ok=True)
        subprocess.run([sys.executable, '-m', 'grpc_tools.protoc', f'-I{proto.parent}', f'--python_out={out}',
                        f'--grpc_python_out={out}', proto.name], check=True)
    sys.path.insert(0, str(out))
    import emulator_controller_pb2 as pb
    import emulator_controller_pb2_grpc as pbg
    return grpc, pb, pbg


def running_emulators():
    """{name: (grpc port, token)} of the emulators running (their discovery files)"""
    run = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')) / 'avd' / 'running'
    found = {}
    for ini in run.glob('pid_*.ini'):
        try:
            os.kill(int(ini.stem[4:]), 0)
            cfg = dict(line.rstrip('\n').split('=', 1) for line in ini.open() if '=' in line)
            found[f"emulator-{cfg.get('port.serial', '?')}"] = (int(cfg['grpc.port']), cfg.get('grpc.token', ''))
        except (OSError, ValueError, KeyError):
            continue
    return found


class Android(threading.Thread):
    """An Android emulator, through its gRPC API: GPS with speed and course each second (its
    console's geo fix has no course, so pages would see the boat heading north), and the
    phone's pose, lying flat with its top edge at the magnetic heading, from which the emulator
    makes matching accelerometer, magnetometer and gyroscope readings. A slight wobble keeps
    the readings changing, as the emulator only reports changes."""

    def __init__(self, name, port, token, api, interval):
        super().__init__(daemon=True)
        self.name_, self.port, self.token, self.api, self.interval = name, port, token, api, interval
        self.stopped = threading.Event()        # the emulator has gone (or restarted)

    def run(self):
        import random
        from google.protobuf import empty_pb2
        grpc, pb, pbg = self.api
        md = [('authorization', 'Bearer ' + self.token)] if self.token else []
        while not self.stopped.is_set():
            try:
                # IPv6 loopback first: that is where it listens (IPv4 port may be someone else's)
                for host in (f'[::1]:{self.port}', f'127.0.0.1:{self.port}'):
                    stub = pbg.EmulatorControllerStub(grpc.insecure_channel(host))
                    try:
                        stub.getStatus(empty_pb2.Empty(), metadata=md, timeout=5)
                        break
                    except grpc.RpcError:
                        continue
                print(f'puppet: driving the Android emulator {self.name_}')
                # held upright for a moment first: a phone lying flat keeps the screen rotation it
                # had, so this puts it in portrait (the pages take the screen's top edge as heading)
                stub.setPhysicalModel(pb.PhysicalModelValue(target=pb.PhysicalModelValue.ROTATION,
                                                            value=pb.ParameterValue(data=[0, 0, 0])), metadata=md, timeout=5)
                time.sleep(2)
                last_fix = 0
                while not self.stopped.is_set():
                    st = snapshot()
                    if st['lat'] is not None:
                        w = lambda: random.uniform(-0.15, 0.15)
                        # flat (x -90), top at heading H: z = -H
                        stub.setPhysicalModel(pb.PhysicalModelValue(
                            target=pb.PhysicalModelValue.ROTATION,
                            value=pb.ParameterValue(data=[-90 + w(), w(), -st['mag'] + w()])), metadata=md, timeout=5)
                        if time.time() - last_fix >= 1.0:       # GPS: once a second, as a phone
                            moving = st['speed'] > 0.2 and st['cog'] is not None
                            # speed is taken in knots (whatever the .proto says)
                            stub.setGps(pb.GpsState(passiveUpdate=False, latitude=st['lat'], longitude=st['lon'],
                                                    speed=st['speed'] / 0.514444 if moving else 0.0,
                                                    bearing=st['cog'] if moving else st['heading'],
                                                    altitude=0, satellites=12), metadata=md, timeout=5)
                            last_fix = time.time()
                    time.sleep(self.interval)
            except grpc.RpcError as e:
                if self.stopped.is_set():
                    break
                print(f'puppet: Android emulator {self.name_}: {e.code().name}; trying again')
                self.stopped.wait(3)


def watch_emulators(api, interval=0.25):
    """drive every running emulator, picking up ones started, stopped or restarted later"""
    workers = {}        # name -> (port, token, Android)
    said_none = False
    while True:
        found = running_emulators()
        for name, (port, token, w) in list(workers.items()):
            if found.get(name) != (port, token):
                w.stopped.set()
                del workers[name]
                print(f'puppet: Android emulator {name} gone' + (' (restarted)' if name in found else ''))
        for name, (port, token) in found.items():
            if name not in workers:
                w = Android(name, port, token, api, interval)
                workers[name] = (port, token, w)
                w.start()
        if not found and not said_none:
            print('puppet: no Android emulator running yet')
        said_none = not found
        time.sleep(5)


class IOSSim(threading.Thread):
    """The booted iOS Simulator on a host, over ssh: simctl location start (a moving feed; a set
    position has no speed, which the iPhone app takes as no GPS). Moving: from the last position
    sent to the boat each second, at its speed. Stopped: round a 1 m loop slowly."""

    def __init__(self, host):
        super().__init__(daemon=True)
        self.host = host
        self.ctl = f'/tmp/gps-puppet-ssh-{os.getpid()}'
        import atexit
        atexit.register(self.close)

    def close(self):
        """the shared ssh connection: closed, and its socket removed"""
        if os.path.exists(self.ctl):
            subprocess.run(['ssh', '-o', f'ControlPath={self.ctl}', '-O', 'exit', self.host],
                           capture_output=True, timeout=10)
            try:
                os.unlink(self.ctl)
            except FileNotFoundError:
                pass

    def simctl(self, args, waypoints):
        cmd = ['ssh', '-o', 'ControlMaster=auto', '-o', f'ControlPath={self.ctl}', '-o', 'ControlPersist=300',
               self.host, 'xcrun simctl location booted ' + args]
        # waypoints on stdin: a negative latitude would be taken as an option
        r = subprocess.run(cmd, input=''.join(f'{a:.7f},{b:.7f}\n' for a, b in waypoints),
                           capture_output=True, text=True, timeout=20)
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout).strip()[:200])

    def run(self):
        print(f'puppet: driving the iOS Simulator on {self.host}')
        sent = None             # last position sent
        loop_at = None          # (lat, lon, time) of the stopped loop running
        while True:
            try:
                st = snapshot()
                if st['lat'] is None:
                    time.sleep(1)
                    continue
                here = (st['lat'], st['lon'])
                moved = sent is None or math.dist(
                    ((here[0] - sent[0]) * 111320, (here[1] - sent[1]) * 111320 * math.cos(math.radians(here[0]))),
                    (0, 0))
                if sent is not None and (st['speed'] > 0.2 or moved > 1.5):
                    speed = max(st['speed'], moved, 0.3)
                    self.simctl(f'start --speed={speed:.2f} --interval=1 -', [sent, here])
                    sent, loop_at = here, None
                    time.sleep(1)
                    continue
                if loop_at is None or loop_at[:2] != here or time.time() - loop_at[2] > 60:
                    pts = [here, offset(*here, 0.5, 0), offset(*here, 0.5, 0.5), offset(*here, 0, 0.5)] * 30 + [here]
                    self.simctl('start --speed=0.3 --interval=1 -', pts)
                    sent, loop_at = here, (here[0], here[1], time.time())
                time.sleep(0.5)
            except Exception as e:
                print(f'puppet: iOS Simulator on {self.host}: {e}; trying again')
                time.sleep(3)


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
        import websockets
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
    import websockets
    pages: dict[str, Page] = {}
    origins = set()
    browser_ws = None
    grant_id = 0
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
                try:
                    grant_id += 1
                    await browser_ws.send(json.dumps({'id': grant_id, 'method': 'Browser.grantPermissions', 'params': {
                        'origin': origin, 'permissions': ['geolocation', 'sensors']}}))
                    while True:
                        r = json.loads(await asyncio.wait_for(browser_ws.recv(), 5))
                        if r.get('id') == grant_id:
                            break
                    if 'error' in r:
                        print(f"puppet: permissions for {origin}: {r['error'].get('message')}")
                    else:
                        origins.add(origin)
                except Exception:
                    # tried again next time round, on a new connection
                    try:
                        await browser_ws.close()
                    except Exception:
                        pass
                    browser_ws = None
                    break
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
    ap.add_argument('--no-browser', action='store_true', help="no Chrome at all (only the emulators)")
    ap.add_argument('--android', action='store_true', help='drive the running Android emulators too')
    ap.add_argument('--ios', metavar='HOST', help='drive the booted iOS Simulator on HOST (ssh) too')
    ap.add_argument('--api', default='https://wstracker.org', help='tracker server for events and courses on the map')
    ap.add_argument('--eid', type=int, default=None, help='event to start at (its home location and course)')
    ap.add_argument('--interval', type=float, default=0.5, help='seconds between updates to Chrome (default 0.5)')
    args = ap.parse_args()

    # the libraries needed (Chrome: websockets; Android: grpcio): if this Python hasn't got
    # them, the puppet's venv is used
    import importlib.util
    import sys
    need = ([] if args.no_browser else ['websockets']) + (['grpc', 'grpc_tools'] if args.android else [])
    missing = [m for m in need if importlib.util.find_spec(m) is None]
    if missing:
        py = VENV / 'bin' / 'python'
        if py.exists() and sys.executable != str(py):
            os.execv(str(py), [str(py)] + sys.argv)
        raise SystemExit(f'puppet: needs {", ".join(missing)}: python3 -m venv {VENV} && '
                         f'{VENV}/bin/pip install grpcio grpcio-tools websockets')
    # stopped by a signal: tidied up as for Ctrl-C (the ssh connection to the iOS host)
    import signal

    def on_term(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)

    httpd = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    httpd.api, httpd.eid = args.api.rstrip('/'), args.eid
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f'puppet: map on http://127.0.0.1:{args.port}/')

    if args.android:
        api = emulator_api()
        threading.Thread(target=watch_emulators, args=(api,), daemon=True).start()
    if args.ios:
        IOSSim(args.ios).start()

    chrome = None
    if args.no_browser:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return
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
