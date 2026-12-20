#!/usr/bin/env python3
"""Screenshots for WebUI/docs/finish.html (Finishes and results).
Needs the demo server: scripts/docs/demo_server.sh 47340
Run: timeout 600 python3 -u scripts/docs/shots_finish.py   (--signon: only the sign-on list shot)
"""
import asyncio, json, os, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shots import Browser

PORT = 47340
BASE = f'http://127.0.0.1:{PORT}'
API = f'{BASE}/api/event/1'
PW = 'admin123'
R = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
IMG = os.path.join(R, 'WebUI/docs/img/finish')


def api(method, path, body=None):
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={'X-Admin-Password': PW, 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req))


def crop(path, x, y, w, h):
    from PIL import Image
    Image.open(path).crop((x, y, x + w, y + h)).save(path, optimize=True)


def sailor_ids():
    d = json.load(urllib.request.urlopen(f'{BASE}/1/current_positions.json'))
    return sorted(k for k, v in d['sailors'].items() if v.get('role', 'sailor') == 'sailor')


async def main():
    os.makedirs(IMG, exist_ok=True)
    for r in api('GET', '/races')['races']:
        api('DELETE', f'/admin/races/{r["id"]}')
    ids = sailor_ids()
    print('sailors', ids)

    async with Browser(cdp_port=47345) as b:
        await b.size(390, 844, mobile=True)
        await b.go(f'{BASE}/event.html?eid=1', wait=2)
        await b.set_storage('adminPassword_1', PW)

        # live tracking in admin mode: the finish flag button
        await b.go(f'{BASE}/event.html?eid=1', wait=6)
        await b.shot(f'{IMG}/live-flag.png')
        crop(f'{IMG}/live-flag.png', 0, 0, 390, 330)

        # finish recorder, no races yet: New Race dialog
        await b.go(f'{BASE}/finish.html?eid=1', wait=4)
        await b.click('.btn-new')
        await asyncio.sleep(0.5)
        await b.shot(f'{IMG}/new-race.png')
        await b.click('#newRaceDialog .btn-ok')
        await asyncio.sleep(1.5)
        await b.shot(f'{IMG}/ready.png')

        # started 20 minutes ago so the times look like a real race
        race = api('GET', '/races')['races'][-1]
        rid = race['id']
        api('POST', f'/admin/races/{rid}/start', {'start_ts': time.time() - 20 * 60})
        await b.go(f'{BASE}/finish.html?eid=1', wait=5)
        await b.click('#btnSort')
        await asyncio.sleep(0.5)
        await b.shot(f'{IMG}/racing.png')

        # five minutes later: a few finishes and a DNF
        t0 = time.time() - 25 * 60
        api('POST', f'/admin/races/{rid}/start', {'start_ts': t0})
        api('POST', f'/admin/races/{rid}/finish', {'sailor_id': ids[1], 'finish_ts': t0 + 21 * 60 + 14})
        api('POST', f'/admin/races/{rid}/finish', {'sailor_id': ids[4], 'finish_ts': t0 + 22 * 60 + 3})
        api('POST', f'/admin/races/{rid}/finish', {'sailor_id': ids[0], 'finish_ts': t0 + 23 * 60 + 41})
        api('POST', f'/admin/races/{rid}/dnf', {'sailor_id': ids[3]})
        await b.go(f'{BASE}/finish.html?eid=1', wait=5)
        await b.click('#btnSort')
        await asyncio.sleep(0.5)

        # a sailor without a tracker
        await b.click('.btn-add-sailor')
        await asyncio.sleep(0.3)
        await b.type('Visitor 42')
        await asyncio.sleep(0.3)
        await b.ev("window.scrollTo(0,0)")
        await b.shot(f'{IMG}/add-sailor.png')
        await b.click('#addSailorDialog .btn-ok')
        await asyncio.sleep(0.8)
        await b.click('.sailor-row[data-id="M01"] .btn-finish')
        await asyncio.sleep(1.5)
        await b.ev("window.scrollTo(0,0)")
        await b.shot(f'{IMG}/finished.png')

        # end the race
        await b.click('#btnEnd')
        await asyncio.sleep(0.5)
        await b.shot(f'{IMG}/end-race.png')
        await b.click('#endRaceDialog .btn-danger')
        await asyncio.sleep(1.5)
        await b.ev("window.scrollTo(0,0)")
        await b.shot(f'{IMG}/ended-bar.png', selector='.race-bar')
        print('dialogs', b.dialogs, 'errors', b.errors)

        # results page: race 1 done, race 2 under way
        r2 = api('POST', '/admin/races', {'name': 'Race 2'})
        t2 = time.time() - 8 * 60
        api('POST', f'/admin/races/{r2["id"]}/start', {'start_ts': t2})
        api('POST', f'/admin/races/{r2["id"]}/dns', {'sailor_id': ids[2]})
        await b.size(700, 900)
        await b.go(f'{BASE}/results.html?eid=1', wait=5)
        await b.shot(f'{IMG}/results.png')
        crop(f'{IMG}/results.png', 0, 0, 700, await b.ev("Math.ceil(document.querySelector('.auto-refresh').getBoundingClientRect().bottom)+8"))
        print('dialogs', b.dialogs, 'errors', b.errors)

        # the Finish Recorder using the sign-on list (Event Settings: Finish Recorder sailors)
        await signon_list(b)


async def signon_only():
    """--signon: just the sign-on list shot"""
    os.makedirs(IMG, exist_ok=True)
    async with Browser(cdp_port=47345) as b:
        await b.size(390, 844, mobile=True)
        await b.go(f'{BASE}/event.html?eid=1', wait=2)
        await b.set_storage('adminPassword_1', PW)
        await signon_list(b)


async def signon_list(b):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    csv = ('Name,Sail Number\r\nAlice Archer,AUS 10\r\nBen Ng,AUS 1234\r\nChloe Davis,AUS 7\r\n'
           'Dan Ritchie,NZL 88\r\nEmma Walsh,AUS 302\r\nFinn Moore,AUS 55\r\n')
    prev = api('POST', '/signon/admin/sailors/import', {'csv': csv, 'list_name': 'Entrants'})
    api('POST', '/signon/admin/sailors/import', {'csv': csv, 'list_name': 'Entrants', 'commit': True,
                                                 'revision': prev['revision']})
    today = datetime.now(ZoneInfo('Australia/Melbourne')).date().isoformat()
    sid = api('POST', '/signon/admin/sessions/create', {'local_date': today, 'period': 'other',
              'label': 'Saturday racing', 'opens': '00:00', 'closes': '23:58', 'due': '23:59'})['sid']
    board = {s['name']: s for s in api('GET', f'/signon/admin/s/{sid}/board')['sailors']}
    for name in ('Alice Archer', 'Ben Ng', 'Chloe Davis', 'Dan Ritchie', 'Emma Walsh'):
        api('POST', f'/signon/admin/s/{sid}/action', {'sailor_id': board[name]['id'], 'action': 'on',
                                                      'sail_number': board[name]['sail_number']})
    api('POST', f'/signon/admin/s/{sid}/action', {'sailor_id': board['Dan Ritchie']['id'], 'action': 'off'})
    api('POST', '/admin/settings', {'set': {'finish_list': 'signon'}})
    try:
        r = api('POST', '/admin/races', {'name': 'Race 3'})
        t0 = time.time() - 31 * 60
        api('POST', f'/admin/races/{r["id"]}/start', {'start_ts': t0})
        api('POST', f'/admin/races/{r["id"]}/finish', {'sailor_id': 'signon-' + board['Chloe Davis']['id'],
                                                       'finish_ts': t0 + 28 * 60 + 9, 'name': 'Chloe Davis (AUS 7)'})
        await b.size(390, 844, mobile=True)
        await b.go(f'{BASE}/finish.html?eid=1', wait=5)
        await b.click('#btnSort')
        await asyncio.sleep(0.5)
        await b.ev("window.scrollTo(0,0)")
        await b.shot(f'{IMG}/signon-list.png')
        print('signon list:', await b.ev("document.getElementById('signonNote').textContent"),
              await b.ev("[...document.querySelectorAll('.sailor-name')].map(e => e.textContent).join(' | ')"))
        print('dialogs', b.dialogs, 'errors', b.errors)
    finally:
        api('POST', '/admin/settings', {'reset': ['finish_list']})


asyncio.run(signon_only() if '--signon' in sys.argv else main())
