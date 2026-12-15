#!/usr/bin/env python3
"""Screenshots for WebUI/docs/tracking.html (live tracking for viewers).

Needs the demo server running:  scripts/docs/demo_server.sh 47300
Run:  timeout 600 python3 -u scripts/docs/shots_tracking.py
Adds fake extra trackers (UDP) and divisions (admin API) to the demo event.
"""
import asyncio, json, os, socket, sys, threading, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shots import Browser

PORT = 47300
CDP = 47305
BASE = f'http://127.0.0.1:{PORT}'
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
IMG = os.path.join(ROOT, 'WebUI', 'docs', 'img', 'tracking')
ONLY = sys.argv[1:]          # optional: names of shots to take

# extra fake trackers: id -> packet fields (sent every 2 s while the script runs)
EXTRA = {
    'Kate W':    dict(role='sailor', lat=-37.99700, lon=145.06420, spd=0.0, hdg=0, bat=64, sig=3, nsats=0),
    'Chris L':   dict(role='sailor', lat=-37.99960, lon=145.05600, spd=9.4, hdg=250, bat=52, sig=2, nsats=6, hac=160.0),
    'Tom B':     dict(role='sailor', lat=-37.99660, lon=145.06560, spd=0.0, hdg=90, bat=15, sig=2, nsats=9, stopped=True),
    'Beach Cam': dict(role='spectator', lat=-37.99420, lon=145.06350, spd=0.0, hdg=200, bat=95, sig=4, nsats=11),
}
assist_on = threading.Event()
stop_inject = threading.Event()


def injector():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.5)
    seq = 0
    while not stop_inject.is_set():
        for tid, f in EXTRA.items():
            seq += 1
            p = dict(id=tid, eid=1, sq=seq, ts=int(time.time()), ast=False, ver='1.12.0', **f)
            if tid == 'Chris L' and assist_on.is_set():
                p['ast'] = True
            sock.sendto(json.dumps(p).encode(), ('127.0.0.1', PORT))
            try:
                sock.recvfrom(512)
            except OSError:
                pass
        stop_inject.wait(2)


def api(path, data, method='POST'):
    req = urllib.request.Request(BASE + path, data=json.dumps(data).encode(), method=method,
                                 headers={'X-Admin-Password': 'admin123', 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req))


def positions():
    return json.load(urllib.request.urlopen(BASE + '/1/current_positions.json'))['sailors']


def setup():
    # give the simulated sailors divisions (as an admin would on the Edit dialog)
    sims = sorted(i for i, s in positions().items() if s.get('role') == 'sailor' and i not in EXTRA)
    divs = ['Div2', 'Div3', 'Div4']
    for n, sid in enumerate(sims):
        api(f'/api/event/1/admin/user/{urllib.request.quote(sid)}', {'division': divs[n % 3]})
    api('/api/event/1/admin/user/Kate%20W', {'division': 'Div4'})
    api('/api/event/1/admin/user/Chris%20L', {'division': 'Div3'})
    api('/api/event/1/admin/user/Tom%20B', {'division': 'Div2'})


async def clip(b, path, x, y, w, h):
    """PNG of a region of the page (CSS px)"""
    import base64
    r = await b.cmd('Page.captureScreenshot', format='png', clip=dict(x=x, y=y, width=w, height=h, scale=1))
    open(path, 'wb').write(base64.b64decode(r['data']))


async def rect(b, sel):
    return await b.ev(f"(()=>{{const r=document.querySelector({json.dumps(sel)}).getBoundingClientRect();return [r.x,r.y,r.width,r.height]}})()")


def want(name):
    return not ONLY or name in ONLY


async def main():
    os.makedirs(IMG, exist_ok=True)
    threading.Thread(target=injector, daemon=True).start()
    time.sleep(4)
    setup()
    time.sleep(3)
    ev = f'{BASE}/event.html?eid=1'
    async with Browser(cdp_port=CDP) as b:
        # ---- the way in: front page and event home ----
        await b.size(1100, 760)
        if want('front'):
            await b.go(f'{BASE}/index.html', wait=3)
            await b.click('#q')
            await b.type('demo')
            await asyncio.sleep(1)
            d = await rect(b, '#drop')
            await clip(b, f'{IMG}/front-search.png', 0, 0, 1100, d[1] + d[3] + 16)
        if want('home'):
            await b.size(390, 480, mobile=True)
            await b.go(f'{BASE}/home.html?eid=1', wait=3)
            await b.shot(f'{IMG}/event-home.png')
            await b.size(1100, 760)

        # ---- the live map on a desktop ----
        await b.size(1280, 800)
        await b.go(ev, wait=8)
        if want('map'):
            await b.shot(f'{IMG}/map.png')
        if want('list'):
            await b.size(1280, 1200)
            await asyncio.sleep(4)
            await b.shot(f'{IMG}/tracking-list.png', selector='.info-panel', pad=4)
            await b.size(1280, 800)
            await asyncio.sleep(2)
        if want('markers'):
            # zoom in on a group of sailors with labels and tails
            await b.ev("map._userPanned=true; (()=>{const s=currentPositions.sailors; const ids=Object.keys(s).filter(i=>s[i].role==='sailor' && !['Kate W','Tom B','Chris L'].includes(i)); "
                       "const ll=ids.map(i=>[s[i].lat,s[i].lon]); map.fitBounds(L.latLngBounds(ll),{maxZoom:17,paddingTopLeft:[60,60],paddingBottomRight:[360,60]});})()")
            await asyncio.sleep(4)
            await clip(b, f'{IMG}/markers.png', 0, 0, 960, 800)
        if want('popup'):
            sid = await b.ev("Object.keys(currentPositions.sailors).filter(i=>currentPositions.sailors[i].role==='sailor' && !['Kate W','Tom B','Chris L'].includes(i)).sort()[0]")
            await b.ev(f"centerOnSailor({json.dumps(sid)})")
            await asyncio.sleep(3)
            # tick Display Track in the popup
            await b.ev("document.querySelector('.leaflet-popup .popup-checkbox input').click()")
            await asyncio.sleep(3)
            await b.ev(f"sailorMarkers[{json.dumps(sid)}].openPopup()")
            await asyncio.sleep(1)
            p = await rect(b, '.leaflet-popup')
            await clip(b, f'{IMG}/popup.png', max(0, p[0] - 120), max(0, p[1] - 20), p[2] + 240, p[3] + 150)
            await b.ev("map.closePopup()")
        if want('divisions'):
            await b.go(ev, wait=7)
            o = await rect(b, '#orderButtons')
            await clip(b, f'{IMG}/division-buttons.png', 0, 0, o[0] + o[2] + 20, o[1] + o[3] + 12)
            await b.click('#divisionFilterBtn')
            await asyncio.sleep(1)
            await b.shot(f'{IMG}/sort-filter.png', selector='#trackingControlsOverlay .event-modal', pad=6)
            await b.ev("hideTrackingControls()")
        if want('course'):
            await b.go(ev, wait=7)
            await b.ev("pickOrder('Div4')")
            await asyncio.sleep(2)
            await clip(b, f'{IMG}/course.png', 0, 60, 960, 560)
            await b.ev("pickOrder('Div2')")
        if want('wind'):
            await b.shot(f'{IMG}/wind-box.png', selector='.wind-box', pad=40)
        if want('menu'):
            await b.go(ev, wait=6)
            await b.click('#menuBtn')
            await b.ev("document.getElementById('featuresSubmenu').classList.add('visible'); document.getElementById('mapSubmenu').classList.add('visible')")
            await asyncio.sleep(1)
            await b.shot(f'{IMG}/menu.png', selector='#menuPanel', pad=6)
            await b.click('#menuBtn')
        if want('info'):
            await b.go(ev, wait=6)
            await b.click('#eventBanner')
            await asyncio.sleep(1.5)
            await b.shot(f'{IMG}/event-info.png', selector='#eventModalOverlay .event-modal', pad=6)

        # ---- an assist request, as viewers see it ----
        if want('assist'):
            assist_on.set()
            await b.go(ev, wait=8)
            m = await b.ev("(()=>{const r=sailorMarkers['Chris L'].getElement().getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()")
            await clip(b, f'{IMG}/assist-marker.png', m[0] - 110, m[1] - 80, 220, 160)
            await b.shot(f'{IMG}/assist-list.png', selector='.info-panel', pad=4)
            assist_on.clear()

        # ---- on a phone ----
        if want('phone'):
            await b.size(390, 844, mobile=True)
            await b.go(ev, wait=8)
            await b.shot(f'{IMG}/phone-map.png')
            await b.click('.panel-header h3')
            await asyncio.sleep(4)
            await b.ev("map.zoomIn()")      # as a pinch-zoom would
            await asyncio.sleep(4)
            await b.shot(f'{IMG}/phone-collapsed.png')
        print('dialogs', b.dialogs)
        print('errors', b.errors)
    stop_inject.set()
    # clear the assist flag on the server again
    time.sleep(3)


asyncio.run(main())
