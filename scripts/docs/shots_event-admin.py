#!/usr/bin/env python3
"""Screenshots for the event-admin guide (WebUI/docs/event-admin.html).

Needs a demo server first:  scripts/docs/demo_server.sh 47350 > LOG &
  python3 scripts/docs/shots_event-admin.py [LOG]
Adds fake events, a URL name, a registration list and an event setting to the demo
server, then takes every picture in WebUI/docs/img/event-admin/.
"""
import asyncio, json, os, re, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shots import Browser

PORT = 47350
CDP = 47355
BASE = f'http://127.0.0.1:{PORT}'
R = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
OUT = os.path.join(R, 'WebUI/docs/img/event-admin')
LOG = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.environ.get('DOCS_WORK', '/tmp'), f'demo{PORT}.log')


def api(method, path, body=None, headers=None):
    h = {'Content-Type': 'application/json', **(headers or {})}
    req = urllib.request.Request(BASE + path, method=method, headers=h,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {'status': e.code, 'error': e.read().decode()[:200]}


MGR = {'X-Manager-Password': 'mgr'}
ADM = {'X-Admin-Password': 'admin123'}


def setup():
    names = {e['name']: e['eid'] for e in api('GET', '/api/events')['events']}
    api('PATCH', '/api/manage/event/1', {'slug': 'democlub'}, MGR)
    extra = [
        dict(name='Demo Regatta 2027', slug='demoregatta', priority=1, admin_emails='entries@example.com',
             description='Two days of slalom and course racing. Entries open now.',
             timezone='Australia/Sydney', home_location='Sydney, Australia', home_lat=-33.86, home_lon=151.21,
             enable_signon=True),
        dict(name='Lakeside Windsurfers', slug='lakeside', description='Wednesday twilight racing on the lake.',
             timezone='Australia/Sydney', home_location='Canberra, Australia', home_lat=-35.29, home_lon=149.12),
        dict(name='Harbour Boardsailing Club', description='Sunday morning racing, all levels welcome.',
             timezone='Pacific/Auckland', home_location='Wellington, New Zealand', home_lat=-41.29, home_lon=174.78),
    ]
    for ev in extra:
        if ev['name'] not in names:
            r = api('POST', '/api/manage/event', {**ev, 'admin_password': 'admin123',
                                                  'tracker_password': 'demotrack'}, MGR)
            names[ev['name']] = r['eid']
    # an event admin's own description for the club (an "event setting")
    api('POST', '/api/event/1/admin/settings',
        {'set': {'description': 'Club racing every Saturday afternoon on the bay. Briefing 1:30 pm, first start 2 pm.'},
         'reset': []}, ADM)
    # fake confirmed and pending entries for the regatta, written straight to its private file
    m = re.search(r'DATA_DIR=(\S+)', open(LOG).read())
    rid = names['Demo Regatta 2027']
    d = os.path.join(m.group(1), 'private', str(rid))
    os.makedirs(d, exist_ok=True)
    people = [('Alex Example', 'AUS 101', 'Demo Sailing Club', 'Male', 78, 'Both', True),
              ('Sam Sample', 'AUS 202', 'Lakeside Windsurfers', 'Female', 61, 'Both', True),
              ('Jo Placeholder', 'AUS 303', 'Demo Sailing Club', 'Non-binary', 70, 'Saturday', True),
              ('Chris Test', 'AUS 404', 'Harbour Boardsailing Club', 'Male', 85, 'Sunday', False),
              ('Pat Dummy', 'AUS 505', 'Lakeside Windsurfers', 'Female', 58, 'Both', True)]
    with open(os.path.join(d, 'registrations.jsonl'), 'w') as f:
        for i, (n, sail, club, g, w, days, ok) in enumerate(people):
            f.write(json.dumps({'name': n, 'email': f'sailor{i + 1}@example.com', 'phone': f'0400 000 00{i + 1}',
                                'sail_number': sail, 'wcaa': '', 'club': club, 'gender': g, 'weight': w,
                                'dob': '', 'days': days, 'registered': time.time(), 'confirmed': ok}) + '\n')
    return rid


async def main():
    rid = setup()
    os.makedirs(OUT, exist_ok=True)
    async with Browser(cdp_port=CDP) as b:
        # ---- the front page: list and search (desktop) ----
        await b.size(1100, 900)
        await b.go(BASE + '/index.html', wait=3)
        await b.ev("document.querySelector('.features').closest('section').remove()")
        await b.shot(f'{OUT}/front.png', selector='main > section:nth-of-type(2)', pad=6)
        await b.click('#q')
        await b.type('regatta')
        await asyncio.sleep(0.8)
        await b.ev("window.scrollTo(0,0)")
        # the search box and its open list (the list hangs below the header)
        await b.ev("(() => { const a = document.querySelector('.search').getBoundingClientRect(),"
                   " c = document.getElementById('drop').getBoundingClientRect(), d = document.createElement('div');"
                   " d.id = 'clipbox'; Object.assign(d.style, {position: 'absolute', left: (a.left - 10) + 'px',"
                   " top: (a.top + scrollY - 10) + 'px', width: (a.width + 20) + 'px',"
                   " height: (c.bottom - a.top + 20) + 'px', pointerEvents: 'none'}); document.body.append(d); })()")
        await b.shot(f'{OUT}/search.png', selector='#clipbox')

        # ---- the event home page (phone) ----
        await b.size(390, 640, mobile=True)
        await b.go(BASE + '/democlub/', wait=3)
        await b.shot(f'{OUT}/home.png')
        # admin mode: the menu gets Event Settings, the page a Sign-On Admin link
        await b.set_storage('adminPassword_1', 'admin123')
        await b.size(390, 780, mobile=True)
        await b.go(BASE + '/democlub/home.html', wait=3)
        await b.click('#menuBtn')
        await b.shot(f'{OUT}/home-admin.png')

        # ---- Event Settings (a tall phone, so the whole form shows) ----
        await b.size(390, 1760, mobile=True)
        await b.go(BASE + '/democlub/home.html', wait=3)
        await b.click('#menuBtn')
        await b.click('#menuSettings')
        await b.wait_for("document.getElementById('sFields').style.display === ''")
        await b.ev("document.getElementById('sTp').value = ''")    # never show a password
        await b.ev("document.activeElement.blur()")
        await b.shot(f'{OUT}/settings.png', selector='#sForm', pad=4)
        await b.size(390, 700, mobile=True)
        await b.click('#sPick')
        await b.wait_for("!document.getElementById('pickUse').disabled", timeout=20)
        await asyncio.sleep(3)
        await b.shot(f'{OUT}/picker.png')
        await b.click('#pickCancel')

        # ---- registrations (desktop) ----
        await b.size(1440, 520)
        await b.go(BASE + '/demoregatta/home.html', wait=1)
        await b.set_storage(f'adminPassword_{rid}', 'admin123')
        await b.go(BASE + '/demoregatta/registrations.html', wait=3)
        # wide enough for the whole table, Edit and Delete included
        await b.ev("document.querySelector('.container').style.maxWidth = '1420px'")
        await b.shot(f'{OUT}/registrations.png')
        await b.size(1280, 800)
        await b.go(BASE + '/demoregatta/event.html', wait=5)
        await b.wait_for("document.getElementById('registrationSection').style.display === ''")
        await b.ev("toggleAdminPanel()")
        await asyncio.sleep(1)
        await b.shot(f'{OUT}/live-registrations.png', selector='#registrationSection', pad=6)

        # ---- the site manager's page (desktop) ----
        await b.size(1100, 900)
        await b.go(BASE + '/manage.html', wait=2)
        await b.ev("document.getElementById('managerPassword').value = 'mgr'; login()")
        await b.wait_for("document.querySelectorAll('.event-card').length > 1")
        await b.ev("document.querySelectorAll('.event-card').forEach((c, i) => { if (i > 1) c.remove(); })")
        await b.shot(f'{OUT}/manage.png', selector='#eventsSection', pad=4)
        await b.size(1100, 2200)
        await b.ev("editEvent(1)")
        await b.wait_for("document.getElementById('eventModal').classList.contains('visible')")
        await asyncio.sleep(0.5)
        await b.ev("for (const id of ['adminPassword', 'trackerPassword']) document.getElementById(id).value = ''")
        await b.shot(f'{OUT}/manage-edit.png', selector='#eventModal .modal-content', pad=0)
        if b.errors:
            print('page errors:', *b.errors, sep='\n  ')
    print('done')


asyncio.run(main())
