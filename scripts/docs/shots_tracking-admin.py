#!/usr/bin/env python3
"""Screenshots for WebUI/docs/tracking-admin.html (Managing trackers).

Needs the demo server running:  scripts/docs/demo_server.sh 47310
Adds fake extras (an assist, an idle phone, a GT06 tracker, some overrides) then
takes every picture into WebUI/docs/img/tracking-admin/.
"""
import asyncio, json, os, socket, sys, threading, time, types, urllib.request

R = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, os.path.join(R, 'scripts', 'docs'))
sys.path.insert(0, os.path.join(R, 'server'))
from shots import Browser

PORT = 47310
CDP = 47315
BASE = f'http://127.0.0.1:{PORT}'
OUT = os.path.join(R, 'WebUI', 'docs', 'img', 'tracking-admin')
ADMIN = 'admin123'
stop = threading.Event()


def api(path, data=None, method=None, hdr='X-Admin-Password', pw=ADMIN):
    req = urllib.request.Request(BASE + path, method=method or ('POST' if data is not None else 'GET'),
                                 data=None if data is None else json.dumps(data).encode(),
                                 headers={hdr: pw, 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req))


def phone_sender():
    """two extra fake phones: one asking for assistance, one idle on the beach"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.5)
    sq = 0
    lat, lon = -37.9972, 145.0598
    while not stop.is_set():
        sq += 1
        lat += 0.00001
        pkts = [
            {"id": "PeterK 233", "eid": 1, "sq": sq, "ts": int(time.time()), "lat": round(lat, 6), "lon": lon,
             "hac": 4.0, "spd": 0.4, "hdg": 120, "ast": True, "bat": 71, "sig": 3, "role": "sailor", "ver": "1.12.0"},
            {"id": "AnnaB 118", "eid": 1, "sq": sq, "ts": int(time.time()), "lat": -38.0005, "lon": 145.0651,
             "hac": 6.0, "spd": 0, "hdg": 0, "ast": False, "bat": 93, "sig": 4, "role": "sailor", "ver": "1.12.0",
             "idle": True},
        ]
        for p in pkts:
            s.sendto(json.dumps(p).encode(), ('127.0.0.1', PORT))
            try:
                s.recvfrom(512)
            except OSError:
                pass
        stop.wait(2)


def start_gt06():
    """a simulated GT06 tracker on the event (999 01 ... routes to event 1); id G + last 6 digits"""
    from gt06_device_sim import GT06DeviceSim
    ent = types.SimpleNamespace(lat=-37.9978, lon=145.0640, spd=3.0, hdg=200)
    sim = GT06DeviceSim(imei='999010000123456', host='127.0.0.1', port=PORT + 1, entity=ent, freq=2, hbt_interval=60)
    sim.start()
    return sim


def setup():
    threading.Thread(target=phone_sender, daemon=True).start()
    gt = start_gt06()
    time.sleep(6)
    # some overrides: divisions and a friendly name for the GT06 unit
    for sid, ov in {'ChrisJ 900': {'division': 'Open'}, 'DanielU 812': {'division': 'Open'},
                    'MeganG 564': {'division': 'Women'}, 'SarahS 397': {'division': 'Women'},
                    'HelenU 610': {'division': 'Women'}, 'GaryI 622': {'division': 'Masters'},
                    'G123456': {'name': 'Tom R', 'division': 'Masters'},
                    'Rescue01': {'name': 'Rescue boat'}}.items():
        api(f'/api/event/1/admin/user/{urllib.parse.quote(sid)}', ov)
    api('/api/event/1/admin/start/G123456', {})     # the GT06 unit starts out idle
    time.sleep(6)
    return gt


async def admin_map(b, w=1280, h=800, mobile=False):
    await b.size(w, h, mobile=mobile)
    await b.go(f'{BASE}/event.html?eid=1', wait=1)
    await b.set_storage('adminPassword_1', ADMIN)
    await b.go(f'{BASE}/event.html?eid=1', wait=6)
    await b.wait_for("document.getElementById('adminMenuBtn').style.display==='flex'")


async def open_popup(b, sid, zoom=17):
    await b.ev(f"centerOnSailor({json.dumps(sid)})")
    await asyncio.sleep(1.5)


async def main():
    os.makedirs(OUT, exist_ok=True)
    gt = setup()
    try:
        async with Browser(cdp_port=CDP) as b:
            P = lambda n: os.path.join(OUT, n)

            # 1. the ☰ menu with Admin, before logging in (phone size)
            await b.size(390, 844, mobile=True)
            await b.go(f'{BASE}/event.html?eid=1', wait=5)
            await b.click('#menuBtn')
            await asyncio.sleep(0.5)
            await b.shot(P('menu-admin.png'), selector='#menuPanel', pad=6)

            # 2. the password box (nothing typed)
            await b.click('#menuAdmin')
            await asyncio.sleep(0.8)
            await b.shot(P('password.png'), selector='[role=dialog]', pad=10)
            await b.key('Escape', vk=27)

            # 3. admin mode: the admin panel (⚙)
            await admin_map(b, 390, 844, mobile=True)
            await b.shot(P('admin-map.png'))
            await b.click('#adminMenuBtn')
            await asyncio.sleep(0.8)
            await b.shot(P('admin-panel.png'), selector='#adminPanel', pad=0)
            await b.ev("document.getElementById('adminPanel').classList.remove('visible')")

            # 4. a tracker's popup in admin mode, and the edit dialog
            await admin_map(b)
            await open_popup(b, 'DanielU 812')
            await b.shot(P('popup.png'), selector='.leaflet-popup', pad=6)
            await b.ev("map.closePopup(); showEditUser('MeganG 564')")
            await asyncio.sleep(0.5)
            await b.ev("document.getElementById('editUserName').value='Megan G'")
            await b.shot(P('edit-user.png'), selector='.edit-user-dialog', pad=6)
            await b.ev("closeEditUser()")

            # 5. assistance: the alert at the top of the list and the popup
            await b.ev("map.closePopup()")
            await asyncio.sleep(3)
            await b.shot(P('assist-list.png'), selector='.info-panel', pad=4)
            await open_popup(b, 'PeterK 233')
            await b.shot(P('assist-popup.png'), selector='.leaflet-popup', pad=6)
            await b.ev("map.closePopup()")

            # 6. an idle tracker (Start button) in the info box
            await b.ev("centerOnSailor('AnnaB 118')")
            await asyncio.sleep(1.5)
            idle_sel = '#trackerInfoOverlay .edit-user-dialog' if await b.ev(
                "document.getElementById('trackerInfoOverlay').classList.contains('visible')") else '.leaflet-popup'
            await b.shot(P('idle-popup.png'), selector=idle_sel, pad=6)
            await b.ev("map.closePopup(); closeTrackerInfo()")

            # 7. find a tracker by the number on its label
            await b.click('#trackerSearchBtn')
            await b.type('123456')
            await b.ev("onTrackerSearch()")
            await asyncio.sleep(1)
            await b.shot(P('search.png'), selector='.info-panel', pad=4)

            # 8. the Users page
            await b.size(1100, 590)
            await b.go(f'{BASE}/users.html?eid=1', wait=4)
            await b.shot(P('users.png'))

            # 9. site manager: GT06 Trackers tab
            await b.go(f'{BASE}/manage.html', wait=2)
            await b.ev("document.getElementById('managerPassword').value='mgr'; login()")
            await asyncio.sleep(2)
            await b.click('#tabBtnTrackers')
            await asyncio.sleep(3)
            await b.shot(P('manage-gt06.png'), selector='#trackersSection', pad=6)
            print('dialogs', b.dialogs, 'errors', b.errors)
    finally:
        stop.set()
        gt.stop()


import urllib.parse
asyncio.run(main())
