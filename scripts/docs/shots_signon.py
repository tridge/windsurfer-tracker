#!/usr/bin/env python3
"""Screenshots for the Sign-on guide (WebUI/docs/signon.html), from a fresh demo server:
    scripts/docs/demo_server.sh 47330 > $DOCS_WORK/demo47330.log 2>&1 &
    timeout 600 python3 -u scripts/docs/shots_signon.py
Sets up fake sailor lists, sessions and sign-ons itself (through the admin page and the API)."""
import asyncio, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shots import Browser

PORT = int(os.environ.get('PORT', 47330))
CDP = int(os.environ.get('CDP', 47335))
BASE = f'http://127.0.0.1:{PORT}'
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
IMG = os.path.join(ROOT, 'WebUI/docs/img/signon')
ADMIN = {'X-Admin-Password': 'admin123'}
CODE = '2468'
TZ = ZoneInfo('Australia/Melbourne')
LOG = os.environ.get('DEMO_LOG', os.path.join(os.environ.get('DOCS_WORK', '/tmp'), f'demo{PORT}.log'))

MEMBERS = [  # last, first, sail, AS number, mobile, emergency contact, emergency phone (all made up)
    ('Example', 'Alex', 'AUS 101', '9000101', '0400 000 001', 'Jordan Example', '0400 000 101'),
    ('Sample', 'Sam', 'AUS 102', '9000102', '0400 000 002', 'Kerry Sample', '0400 000 102'),
    ('Demo', 'Jo', 'AUS 103', '9000103', '0400 000 003', 'Max Demo', '0400 000 103'),
    ('Placeholder', 'Pat', 'AUS 104', '9000104', '0400 000 004', 'Lou Placeholder', '0400 000 104'),
    ('Test', 'Chris', 'AUS 105', '9000105', '0400 000 005', 'Dana Test', '0400 000 105'),
    ('Fictional', 'Robin', 'AUS 106', '9000106', '0400 000 006', 'Ash Fictional', '0400 000 106'),
    ('Madeup', 'Casey', 'AUS 107', '9000107', '0400 000 007', 'Rae Madeup', '0400 000 107'),
    ('Pretend', 'Jamie', 'AUS 108', '9000108', '0400 000 008', 'Sky Pretend', '0400 000 108'),
    ('Dummy', 'Taylor', 'AUS 109', '9000109', '0400 000 009', 'Noel Dummy', '0400 000 109'),
    ('Mock', 'Morgan', 'AUS 110', '9000110', '0400 000 010', 'Bo Mock', '0400 000 110'),
    ('Imaginary', 'Drew', 'AUS 111', '9000111', '0400 000 011', 'Cam Imaginary', '0400 000 111'),
    ('Notreal', 'Lee', 'AUS 112', '9000112', '0400 000 012', '', ''),
]
SHARED = [  # a shared list file (ID, Name, Sail Number, Other Sail Numbers, Mobile, ...)
    ('DA-1', 'Sam Sample', 'AUS 102', 'KA 102', '0400 000 002', 'Kerry Sample', '0400 000 102'),
    ('DA-2', 'Kim Specimen', 'AUS 201', '', '0400 000 021', 'Val Specimen', '0400 000 121'),
    ('DA-3', 'Avery Standin', 'AUS 202', '', '0400 000 022', 'Rory Standin', '0400 000 122'),
    ('DA-4', 'Quinn Hypothetical', 'AUS 203', 'AUS 2030', '0400 000 023', '', ''),
]


def api(method, path, body=None, headers=None):
    h = {'Content-Type': 'application/json', **(headers or {})}
    req = urllib.request.Request(BASE + path, method=method, headers=h,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
            return json.loads(data) if r.headers.get_content_type() == 'application/json' else data
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'{method} {path}: {e.code} {e.read()[:300]}')


adm = lambda m, p, b=None: api(m, '/api/event/1/signon/admin' + p, b, ADMIN)
pub = lambda m, p, b=None: api(m, '/api/event/1/signon' + p, b, {'X-Signon-Code': CODE})


def setup_files(tmp):
    """the club's CSV export to upload, and the shared list file in the server's shared dir"""
    csvp = os.path.join(tmp, 'Demo SC members.csv')
    with open(csvp, 'w') as f:
        f.write('Last Name,First Name,Sail Number,Australian Sailing Number,Mobile,'
                'Emergency Contact Name,Emergency Contact Phone\n')
        for r in MEMBERS:
            f.write(','.join(r) + '\n')
    data_dir = re.search(r'DATA_DIR=(\S+)', open(LOG).read()).group(1)
    with open(os.path.join(data_dir, 'shared', 'Demo Association.csv'), 'w') as f:
        f.write('ID,Name,Sail Number,Other Sail Numbers,Mobile,Emergency Contact,Emergency Phone\n')
        for r in SHARED:
            f.write(','.join(r) + '\n')
    return csvp


async def click_text(b, text, scope='document'):
    ok = await b.ev(f"""(()=>{{const e=[...{scope}.querySelectorAll('button')].find(x=>x.textContent.trim()==={json.dumps(text)});
                       if(!e)return false;e.scrollIntoView({{block:'center'}});e.click();return true}})()""")
    if not ok:
        raise RuntimeError('no button ' + text)
    await asyncio.sleep(0.8)


async def tag(b, js, id_):
    """give the element js finds an id, for a cropped shot"""
    ok = await b.ev(f"(()=>{{const e=({js});if(!e)return false;e.id={json.dumps(id_)};return true}})()")
    if not ok:
        raise RuntimeError('nothing for ' + js)
    return '#' + id_


async def set_file(b, selector, path):
    doc = await b.cmd('DOM.getDocument')
    n = await b.cmd('DOM.querySelector', nodeId=doc['root']['nodeId'], selector=selector)
    await b.cmd('DOM.setFileInputFiles', files=[path], nodeId=n['nodeId'])
    await asyncio.sleep(1.5)


async def fill(b, selector, text):
    await b.ev(f"(()=>{{const e=document.querySelector({json.dumps(selector)});e.focus();e.value='';}})()")
    await b.type(text)


async def shot(b, name, selector=None, pad=8, full=False):
    p = await b.shot(os.path.join(IMG, name), selector=selector, pad=pad, full=full)
    print('shot', p)


async def main():
    shutil.rmtree(IMG, ignore_errors=True)
    os.makedirs(IMG)
    tmp = tempfile.mkdtemp(prefix='signon-shots-', dir=os.environ.get('DOCS_WORK'))
    csvp = setup_files(tmp)
    adm('POST', '/code', {'code': CODE})
    # the poster, as the public site would make it (any non-local Host gives the public link)
    req = urllib.request.Request(BASE + '/api/event/1/signon/admin/poster.pdf', headers={**ADMIN, 'Host': 'docs.invalid'})
    pdf = os.path.join(tmp, 'poster.pdf')
    open(pdf, 'wb').write(urllib.request.urlopen(req).read())
    subprocess.run(['pdftoppm', '-png', '-r', '60', '-singlefile', pdf, os.path.join(IMG, 'poster')], check=True)

    async with Browser(cdp_port=CDP) as b:
        await b.cmd('Emulation.setLocaleOverride', locale='en-AU')
        await b.cmd('Emulation.setTimezoneOverride', timezoneId='Australia/Melbourne')
        await b.size(1100, 800)
        await b.go(f'{BASE}/signon-admin.html?eid=1', wait=2)
        await b.set_storage('adminPassword_1', 'admin123')

        # ---- Sailors tab: a list from a CSV, a shared list ticked, a sailor added by hand ----
        await b.go(f'{BASE}/signon-admin.html?eid=1', wait=2)
        await click_text(b, 'Sailors')
        await asyncio.sleep(1)
        await fill(b, 'input[placeholder^="New list name"]', 'Demo SC Members')
        await set_file(b, 'input[type=file]:not([style])', csvp)
        prev = await tag(b, "[...document.querySelectorAll('.card .card')].find(c=>/New list from/.test(c.textContent))", 'prev')
        await shot(b, 'import-preview.png', prev)
        await click_text(b, 'Add list')
        await asyncio.sleep(1.5)
        await b.ev("[...document.querySelectorAll('tbody tr')].find(r=>/Demo Association/.test(r.textContent)).querySelector('input[type=checkbox]').click()")
        await asyncio.sleep(1.5)
        # a sailor added by hand (into the club list)
        await click_text(b, 'Add sailor')
        await fill(b, 'input[placeholder="Name"]', 'Frankie Handmade')
        await fill(b, 'input[placeholder="Sail number"]', 'AUS 120')
        await fill(b, 'input[placeholder="Phone"]', '0400 000 030')
        await fill(b, 'input[placeholder="Emergency contact"]', 'Gus Handmade')
        await fill(b, 'input[placeholder="Emergency phone"]', '0400 000 130')
        await fill(b, 'input[placeholder^="Other sail numbers"]', 'AUS 1200')
        ed = await tag(b, "[...document.querySelectorAll('.card .card')].find(c=>c.querySelector('input[placeholder=\"AS Number\"]'))", 'ed')
        await shot(b, 'add-sailor.png', ed)
        await click_text(b, 'Add')
        await asyncio.sleep(1.5)
        lists = await tag(b, "document.querySelectorAll('.card')[0]", 'lists')
        await shot(b, 'lists.png', lists)
        sl = await tag(b, "document.querySelectorAll('.card')[1]", 'sl')
        await b.size(1100, 1400)
        await shot(b, 'sailors.png', sl)
        await b.size(1100, 800)

        # ---- sessions: archived (2 days ago), yesterday PM (one still out), now, tomorrow AM ----
        now = datetime.now(TZ)
        d = lambda n: (now + timedelta(days=n)).date().isoformat()
        s0 = adm('POST', '/sessions/create', {'local_date': d(-2), 'period': 'AM'})
        adm('POST', f"/s/{s0['sid']}/archive", {'reason': 'Racing finished'})
        s1 = adm('POST', '/sessions/create', {'local_date': d(-1), 'period': 'PM'})
        hm = lambda t: t.strftime('%H:%M')
        opens = max(now - timedelta(hours=3), now.replace(hour=0, minute=0))
        closes = min(now + timedelta(hours=2), now.replace(hour=23, minute=30))
        s2 = adm('POST', '/sessions/create', {'local_date': d(0), 'period': 'other', 'label': 'Club racing',
                                              'opens': hm(opens), 'closes': hm(closes), 'due': '23:45'})
        adm('POST', '/sessions/create', {'local_date': d(1), 'period': 'AM'})
        b1 = {r['name']: r['id'] for r in adm('GET', f"/s/{s1['sid']}/board")['sailors']}
        adm('POST', f"/s/{s1['sid']}/action", {'sailor_id': b1['Drew Imaginary'], 'action': 'on', 'sail_number': 'AUS 111',
                                               'reason': 'Signed on at the desk'})
        adm('POST', f"/s/{s1['sid']}/action", {'sailor_id': b1['Alex Example'], 'action': 'on', 'sail_number': 'AUS 101'})
        adm('POST', f"/s/{s1['sid']}/action", {'sailor_id': b1['Alex Example'], 'action': 'off'})

        await b.go(f'{BASE}/signon-admin.html?eid=1', wait=2)
        # show the address as on the public site (the demo server's is 127.0.0.1)
        await b.ev("document.querySelectorAll('.share').forEach(e=>e.textContent=e.textContent.replace(/^http:\\/\\/127\\.0\\.0\\.1:\\d+/,'https://wstracker.org'))")
        await shot(b, 'link-card.png', await tag(b, "document.querySelectorAll('.card')[0]", 'lc'))
        await shot(b, 'new-session.png', await tag(b, "document.querySelectorAll('.card')[1]", 'ns'))
        await b.ev("document.querySelectorAll('.card')[2].id='sc0'")
        await b.size(1100, 1200)
        await b.ev("""(()=>{const c=[...document.querySelectorAll('#main > .card')].slice(2);
                      const w=document.createElement('div');w.id='scs';c[0].before(w);c.forEach(x=>w.appendChild(x))})()""")
        await shot(b, 'sessions.png', '#scs')
        await b.size(1100, 800)

        # ---- the sailor's page, on a phone ----
        await b.size(390, 844, mobile=True)
        await b.go(f'{BASE}/home.html?eid=1', wait=3)
        await shot(b, 'home-link.png', '#links', pad=10)
        await b.go(f'{BASE}/signon.html?eid=1', wait=2)
        await fill(b, 'input[aria-label="Sign-on code"]', CODE)
        await shot(b, 'phone-code.png', '.wrap', pad=0)
        await click_text(b, 'Continue')
        await asyncio.sleep(1)
        await b.ev("document.querySelector('input[type=search]').focus()")
        await b.type('sam')
        await asyncio.sleep(0.5)
        await shot(b, 'phone-search.png', '.wrap', pad=0)
        await b.ev("document.querySelector('.results .row').click()")
        await asyncio.sleep(1.5)
        await shot(b, 'phone-card.png', '.wrap', pad=0)
        await click_text(b, 'Sign On')
        await asyncio.sleep(1.5)
        await b.ev("document.querySelector('label.check input').click()")
        await shot(b, 'phone-signed-on.png', '.wrap', pad=0)
        await click_text(b, 'Done')
        await asyncio.sleep(0.5)
        await shot(b, 'phone-me.png', '.wrap', pad=0)
        await b.ev("document.querySelector('.me .row').click()")
        await asyncio.sleep(1.5)
        await shot(b, 'phone-signoff.png', '.wrap', pad=0)
        await click_text(b, 'Sign Off')
        await asyncio.sleep(1.5)
        await shot(b, 'phone-signed-off.png', '.wrap', pad=0)
        await click_text(b, 'Done')
        # Drew, still out from yesterday
        await b.ev("document.querySelector('input[type=search]').focus()")
        await b.type('drew')
        await asyncio.sleep(0.5)
        await b.ev("document.querySelector('.results .row').click()")
        await asyncio.sleep(1.5)
        await shot(b, 'phone-other-person.png', '.wrap', pad=0)
        await click_text(b, 'Yes, I am Drew Imaginary')
        await asyncio.sleep(1.5)
        await shot(b, 'phone-still-out.png', '.wrap', pad=0)
        await click_text(b, 'Back')
        # someone not on the list
        await b.ev("document.querySelector('input[type=search]').value=''")
        await click_text(b, 'New sailor')
        await fill(b, 'input[autocomplete=name]', 'Riley Newcomer')
        await fill(b, 'input[autocapitalize=characters]', 'AUS 303')
        await fill(b, 'input[autocomplete=tel]', '0400 000 031')
        await b.ev("document.querySelectorAll('.form input')[3].focus()")
        await b.type('Pip Newcomer')
        await b.ev("document.querySelectorAll('.form input')[4].focus()")
        await b.type('0400 000 131')
        await shot(b, 'phone-new-sailor.png', '.wrap', pad=0)
        await click_text(b, 'Add me')
        await asyncio.sleep(1.5)
        await click_text(b, 'Sign On')
        await asyncio.sleep(1.5)
        await b.size(1100, 800)

        # ---- other sign-ons (different phones), and staff marks ----
        roster = {s['name']: s['id'] for s in pub('GET', '/roster')['sailors']}
        dev = lambda n: f'demo-device-{n:02d}'
        def act(name, action, device, sail=None):
            pub('POST', '/action', {'sailor_id': roster[name], 'action': action, 'device': device,
                                    'request_id': f'{name}-{action}-{time.time()}', 'sail_number': sail})
        ons = [('Alex Example', 'AUS 101'), ('Jo Demo', 'AUS 103'), ('Pat Placeholder', 'AUS 104'),
               ('Chris Test', 'AUS 105'), ('Robin Fictional', 'AUS 1066'), ('Casey Madeup', 'AUS 107'),
               ('Jamie Pretend', 'AUS 108'), ('Taylor Dummy', 'AUS 109'), ('Kim Specimen', 'AUS 201')]
        for i, (n, s) in enumerate(ons):
            act(n, 'on', dev(i), s)
        act('Lee Notreal', 'on', dev(2), 'AUS 112')        # on Pat's phone: flagged
        act('Casey Madeup', 'off', dev(5))
        act('Jamie Pretend', 'off', dev(6))
        b2 = {r['name']: r['id'] for r in adm('GET', f"/s/{s2['sid']}/board")['sailors']}
        adm('POST', f"/s/{s2['sid']}/action", {'sailor_id': b2['Taylor Dummy'], 'action': 'ashore',
                                               'reason': 'Seen on the beach, phone flat'})
        adm('POST', f"/s/{s2['sid']}/action", {'sailor_id': b2['Morgan Mock'], 'action': 'withdrawn',
                                               'reason': 'Gear failure, not sailing'})

        # ---- the board ----
        await b.go(f'{BASE}/signon-admin.html?eid=1', wait=2)
        await b.ev("[...document.querySelectorAll('.card')].find(c=>/Club racing/.test(c.querySelector('h2').textContent))"
                   ".querySelector('button').click()")
        await asyncio.sleep(2)
        await b.ev("[...document.querySelectorAll('tbody tr')].find(r=>/Pat Placeholder/.test(r.textContent)).querySelector('.expand').click()")
        await asyncio.sleep(0.5)
        await b.size(1100, 1000)
        await shot(b, 'board.png', '#main', pad=8)
        await click_text(b, 'All')
        await asyncio.sleep(0.5)
        await shot(b, 'board-all.png', '#main', pad=8)
        await click_text(b, 'Signed on, not off')     # a search looks past the filter
        await b.ev("document.querySelector('input[placeholder=\"Find sailor\"]').focus()")
        await b.type('aus 11')
        await asyncio.sleep(0.5)
        await shot(b, 'board-find.png', '#main', pad=8)
        await b.ev("(()=>{const s=document.querySelector('input[placeholder=\"Find sailor\"]');s.value='';s.dispatchEvent(new Event('input'))})()")
        await click_text(b, 'Show log')
        await asyncio.sleep(1)
        lg = await tag(b, "[...document.querySelectorAll('.card')].find(c=>c.querySelector('h2')?.textContent==='Log')", 'lg')
        await shot(b, 'board-log.png', lg)
        # yesterday's board: someone still out after the due time
        await click_text(b, '← Sessions')
        await asyncio.sleep(1)
        await b.ev("[...document.querySelectorAll('.card')].find(c=>/PM/.test(c.querySelector('h2').textContent))"
                   ".querySelector('button').click()")
        await asyncio.sleep(2)
        await shot(b, 'board-overdue.png', '#main', pad=8)
        await b.size(1100, 800)

        # ---- kiosks ----
        await click_text(b, '← Sessions')
        await click_text(b, 'Kiosks')
        await fill(b, 'input[placeholder^="Kiosk name"]', 'Clubhouse tablet 1')
        await click_text(b, 'Create kiosk')
        await asyncio.sleep(1)
        # show the address as on the public site (the demo server's is 127.0.0.1)
        await b.ev("document.querySelectorAll('.share').forEach(e=>e.textContent=e.textContent.replace(/^http:\\/\\/127\\.0\\.0\\.1:\\d+/,'https://wstracker.org'))")
        await shot(b, 'kiosks.png', '#main', pad=8)
        if b.errors:
            print('PAGE ERRORS', b.errors)
        print('dialogs', b.dialogs)
    shutil.rmtree(tmp, ignore_errors=True)
    # keep the PNGs small
    for f in os.listdir(IMG):
        subprocess.run(['optipng', '-quiet', '-o2', os.path.join(IMG, f)], check=False)


asyncio.run(main())
