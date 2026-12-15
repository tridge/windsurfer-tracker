#!/usr/bin/env python3
"""Screenshots for WebUI/docs/review.html (race replays and wind).

Needs the demo server running:  scripts/docs/demo_server.sh 47360 > $DOCS_WORK/demo47360.log
Run:  timeout 600 python3 -u scripts/docs/shots_review.py [shot names...]
Fake data only: an offline simulated race day (two races) for REPLAY_DATE, race markers
added through the admin API, a made-up wind station history and a made-up forecast.
"""
import asyncio, datetime, json, math, os, random, re, subprocess, sys, time, urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shots import Browser

PORT = 47360
CDP = 47365
BASE = f'http://127.0.0.1:{PORT}'
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
IMG = os.path.join(ROOT, 'WebUI', 'docs', 'img', 'review')
ONLY = sys.argv[1:]
TZ = ZoneInfo('Australia/Melbourne')
REPLAY_DATE = '2026-12-12'          # a Saturday: the club's race day
LOGF = REPLAY_DATE.replace('-', '_') + '.jsonl'
NAMES = ['Ava 101', 'Ben 207', 'Chloe 315', 'Dan 422', 'Ella 538', 'Finn 646']


def data_dir():
    log = open(os.path.join(os.environ.get('DOCS_WORK', '/tmp'), 'demo47360.log')).read()
    return re.search(r'DATA_DIR=(\S+)', log).group(1)


def api(path, data=None, method='POST'):
    req = urllib.request.Request(BASE + path, data=json.dumps(data).encode() if data is not None else None,
                                 method=method,
                                 headers={'X-Admin-Password': 'admin123', 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req))


def ts(day, hm):
    d = datetime.datetime.strptime(f'{day} {hm}', '%Y-%m-%d %H:%M').replace(tzinfo=TZ)
    return int(d.timestamp())


def wind_day(day, until=None):
    """a sea breeze day: light NE in the morning, a 14-18 kt SSW sea breeze from about noon"""
    rnd = random.Random(day)
    out, t, end = [], ts(day, '05:00'), until or ts(day, '21:00')
    while t <= end:
        h = datetime.datetime.fromtimestamp(t, TZ).hour + datetime.datetime.fromtimestamp(t, TZ).minute / 60
        sb = 1 / (1 + math.exp(-(h - 12.2) * 2.2))          # sea breeze arriving
        fade = 1 / (1 + math.exp((h - 19.0) * 1.5))         # and dying in the evening
        s = (6 + 2 * math.sin(h)) * (1 - sb) + (15.5 + 1.5 * math.sin(h * 2.1)) * sb * fade + 4 * (1 - fade) * sb
        s = max(0.5, s + rnd.gauss(0, 1.0))
        d = (40 * (1 - sb) + 205 * sb + rnd.gauss(0, 8)) % 360
        out.append({'t': t, 's': round(s, 1), 'g': round(s + 2 + abs(rnd.gauss(2.5, 1.5)), 1),
                    'd': round(d), 'a': round((40 * (1 - sb) + 205 * sb) % 360)})
        t += 60
    return out


def forecast(today):
    rnd = random.Random(7)
    start = datetime.datetime.strptime(today, '%Y-%m-%d') - datetime.timedelta(days=1)
    f = {k: [] for k in ('time', 'wind', 'gust', 'dir', 'temp', 'precip', 'code', 'day')}
    for i in range(24 * 9):
        d = start + datetime.timedelta(hours=i)
        h = d.hour
        day_n = i // 24
        base = [8, 12, 15, 20, 11, 7, 14, 17, 10][day_n]
        sb = 1 / (1 + math.exp(-(h - 12) * 1.5)) * 1 / (1 + math.exp((h - 19) * 1.5))
        w = max(1, base * (0.5 + 0.6 * sb) + rnd.gauss(0, 1))
        f['time'].append(d.strftime('%Y-%m-%dT%H:%M'))
        f['wind'].append(round(w, 1))
        f['gust'].append(round(w * 1.4 + 1, 1))
        f['dir'].append(round((60 + 150 * sb + 30 * day_n) % 360))
        f['temp'].append(round(17 + 8 * math.sin((h - 9) / 24 * 2 * math.pi) + day_n % 3, 1))
        f['precip'].append(round(max(0, rnd.gauss(-1.5, 1.2)), 1) if day_n in (3, 4) else 0.0)
        f['code'].append(61 if day_n in (3, 4) and h % 5 == 0 else (2 if day_n % 2 else 1))
        f['day'].append(1 if 6 <= h <= 20 else 0)
    f.update(updated=datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
             model='ECMWF IFS 0.25°', tz='Australia/Melbourne', lat=-37.9965, lon=145.062)
    return f


def setup():
    D = data_dir()
    ev = os.path.join(D, 'html', '1')
    logs = os.path.join(ev, 'logs')
    work = os.path.join(D, 'review-work')
    os.makedirs(work, exist_ok=True)
    # the replay day: 6 sailors and a support boat, 2 races on the Slalom course
    if not os.path.exists(os.path.join(logs, LOGF)):
        open(os.path.join(work, 'names.txt'), 'w').write('\n'.join(NAMES) + '\n')
        subprocess.run([sys.executable, os.path.join(ROOT, 'server', 'test_client.py'), '--offline',
                        '--date', f'{REPLAY_DATE} 13:30', '--num-races', '2', '--mark-order', '1,2,3,4',
                        '--course', os.path.join(ROOT, 'scripts', 'docs', 'course_slalom.json'),
                        '--sailors', os.path.join(work, 'names.txt'), '--num-sailors', '6', '--num-support', '1',
                        '--num-spectators', '0', '--output', os.path.join(work, LOGF)],
                       check=True, stdout=subprocess.DEVNULL, env=dict(os.environ, TZ='Australia/Melbourne'))
        os.replace(os.path.join(work, LOGF), os.path.join(logs, LOGF))
    # the course was in place before race day (so Review finds it for those times)
    cp = os.path.join(ev, 'course.json')
    c = json.load(open(cp))
    if c.get('updated', 0) > ts('2026-12-01', '09:00'):
        c['updated'] = ts('2026-12-01', '09:00')
        json.dump(c, open(cp, 'w'))
    # wind station history (race day, and today up to now) and a forecast
    today = datetime.datetime.now(TZ).strftime('%Y-%m-%d')
    for day, until in ((REPLAY_DATE, None), (today, int(time.time()))):
        with open(os.path.join(logs, day.replace('-', '_') + '_wind.jsonl'), 'w') as f:
            for r in wind_day(day, until):
                f.write(json.dumps(r) + '\n')
    json.dump(forecast(today), open(os.path.join(ev, 'forecast.json'), 'w'))
    # wait for the server's summary of the day, then mark the two races (as an admin would with +)
    sp = os.path.join(logs, REPLAY_DATE.replace('-', '_') + '_summary.json')
    for _ in range(90):
        if os.path.exists(sp):
            break
        time.sleep(1)
    s = json.load(open(sp))
    if not s['logs'][0].get('sublogs'):
        api(f'/api/event/1/log/{LOGF}/sublog', {'name': 'Race 1', 'start_ts': ts(REPLAY_DATE, '13:31'), 'end_ts': ts(REPLAY_DATE, '13:44')})
        api(f'/api/event/1/log/{LOGF}/sublog', {'name': 'Race 2', 'start_ts': ts(REPLAY_DATE, '13:49'), 'end_ts': ts(REPLAY_DATE, '13:58')})
    s = json.load(open(sp))
    return s['logs'][0]


def want(name):
    return not ONLY or name in ONLY


async def wait_loaded(b):
    await b.wait_for("document.getElementById('loading').style.display === 'none' && "
                     "/Loaded|Found/.test(document.getElementById('status').textContent)", 20)
    await asyncio.sleep(2.5)


async def clip(b, path, selector, pad=0):
    """an element as seen in the viewport (dropdowns vanish from a beyond-viewport capture)"""
    r = await b.ev(f"(() => {{ const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect(); "
                   "return [r.x, r.y, r.width, r.height]; })()")
    res = await b.cmd('Page.captureScreenshot', format='png',
                      clip={'x': max(0, r[0] - pad), 'y': max(0, r[1] - pad), 'width': r[2] + 2 * pad,
                            'height': r[3] + 2 * pad, 'scale': 1})
    import base64
    open(path, 'wb').write(base64.b64decode(res['data']))


async def hover(b, x, y):
    await b.cmd('Input.dispatchMouseEvent', type='mouseMoved', x=x, y=y)
    await asyncio.sleep(0.6)


async def main():
    log = setup()
    race1 = log['sublogs'][0]
    def race_url(users=NAMES):
        return (f'{BASE}/review.html?eid=1&date={REPLAY_DATE}&logts={log["start_ts"]}&racets={race1["start_ts"]}'
                f'&users={",".join(n.replace(" ", "%20") for n in users)}&lat=-37.99655&lon=145.0634&z=16')
    url = race_url()
    async with Browser(cdp_port=CDP, width=1280, height=800) as b:
        await b.go(BASE + '/review.html?eid=1', wait=1)
        await b.ev("localStorage.setItem('mapType', 'esri')")

        # the whole page: a race chosen, all sailors shown, speed graph
        if want('overview'):
            await b.go(url + '&graphs=speed', wait=2)
            await wait_loaded(b)
            await b.shot(f'{IMG}/overview.png')

        # the sidebar: logs, races and sailors
        if want('sidebar'):
            await b.go(url, wait=2)
            await wait_loaded(b)
            await b.shot(f'{IMG}/sidebar.png', selector='#sidebar')

        # the calendar
        if want('date'):
            await b.go(f'{BASE}/review.html?eid=1&date={REPLAY_DATE}', wait=3)
            await b.ev("datePicker.open()")
            await asyncio.sleep(1)
            await b.ev("""(() => { const c = document.querySelector('.flatpickr-calendar'), h = document.getElementById('controls');
                const r = c.getBoundingClientRect(); const box = document.createElement('div'); box.id = 'clipbox';
                Object.assign(box.style, {position:'absolute', left:'0px', top:'0px', width: Math.max(r.right, 560) + 8 + 'px',
                    height: r.bottom + 8 + 'px', pointerEvents:'none'}); document.body.appendChild(box); })()""")
            await b.shot(f'{IMG}/date.png', selector='#clipbox')
            await b.ev("datePicker.close(); document.getElementById('clipbox').remove()")

        # playback: paused part-way through race 1 with one sailor followed
        if want('playback'):
            await b.go(url, wait=2)
            await wait_loaded(b)
            await b.click('#speed-20x')
            await b.click('#play-btn')
            await asyncio.sleep(12)
            await b.click('#play-btn')        # pause
            await b.ev("toggleFollowUser('Chloe 315')")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/playback.png')
            await b.shot(f'{IMG}/timeline.png', selector='#timeline')

        # tail-only playback
        if want('tail'):
            await b.go(url + '&tail=1', wait=2)
            await wait_loaded(b)
            await b.click('#speed-20x')
            await b.click('#play-btn')
            await asyncio.sleep(20)
            await b.click('#play-btn')
            await b.shot(f'{IMG}/tail.png', selector='#map')

        # hovering over a track
        if want('trackhover'):
            await b.go(race_url(['Ella 538']), wait=2)
            await wait_loaded(b)
            xy = await b.ev("""(() => { const d = trackLayers['Ella 538'].trackData; const p = d[Math.floor(d.length * 0.35)];
                const c = map.latLngToContainerPoint([p.lat, p.lon]); const r = map.getContainer().getBoundingClientRect();
                return [c.x + r.left, c.y + r.top]; })()""")
            await hover(b, *xy)
            await asyncio.sleep(1.5)
            await clip(b, f'{IMG}/trackhover.png', '#map')

        # graphs: speed and heading for two sailors, the cursor on the speed graph
        if want('graphs'):
            await b.go(race_url(['Ava 101', 'Dan 422']) + '&graphs=speed,heading', wait=2)
            await wait_loaded(b)
            xy = await b.ev("(() => { const r = document.getElementById('speed-graph').getBoundingClientRect(); return [r.left + r.width * 0.55, r.top + r.height * 0.5]; })()")
            await hover(b, *xy)
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/graphs.png')

        # rubber-band selection on a graph
        if want('select'):
            await b.go(url + '&graphs=speed', wait=2)
            await wait_loaded(b)
            r = await b.ev("(() => { const r = document.getElementById('speed-graph').getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; })()")
            y = r[1] + r[3] / 2
            await b.cmd('Input.dispatchMouseEvent', type='mousePressed', x=r[0] + r[2] * 0.3, y=y, button='left', clickCount=1)
            for i in range(1, 11):
                await b.cmd('Input.dispatchMouseEvent', type='mouseMoved', x=r[0] + r[2] * (0.3 + 0.03 * i), y=y, button='left', buttons=1)
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.3)
            await b.shot(f'{IMG}/select.png', selector='#speed-graph-panel')
            await b.cmd('Input.dispatchMouseEvent', type='mouseReleased', x=r[0] + r[2] * 0.6, y=y, button='left', clickCount=1)

        # the menus
        if want('menus'):
            await b.go(url, wait=2)
            await wait_loaded(b)
            for name, btn, menu in (('options', 'options-btn', 'options-dropdown-content'),
                                    ('graphsmenu', 'graphs-btn', 'graphs-dropdown-content'),
                                    ('export', 'export-btn', 'export-dropdown-content')):
                await b.click('#' + btn)
                await asyncio.sleep(0.5)
                await clip(b, f'{IMG}/{name}.png', '#' + menu, pad=4)
                await b.ev("document.body.click()")
                await asyncio.sleep(0.3)

        # wind graph on the replay
        if want('windgraph'):
            await b.go(race_url(['Ava 101', 'Ben 207', 'Chloe 315']) + '&graphs=speed,wind', wait=2)
            await wait_loaded(b)
            await asyncio.sleep(2)
            await b.ev("document.getElementById('reset-range-btn').click()")
            await asyncio.sleep(1.5)
            # both panels together
            await b.ev("""(() => { const a = document.getElementById('speed-graph-panel').getBoundingClientRect(),
                c = document.getElementById('wind-graph-panel').getBoundingClientRect(); const box = document.createElement('div'); box.id = 'clipbox';
                Object.assign(box.style, {position:'absolute', left:'0px', top: a.top + 'px', width: innerWidth + 'px',
                    height: (c.bottom - a.top) + 'px', pointerEvents:'none'}); document.body.appendChild(box); })()""")
            await b.shot(f'{IMG}/windgraph.png', selector='#clipbox')

        # search
        if want('search'):
            await b.go(f'{BASE}/review.html?eid=1', wait=3)
            await b.click('#search-btn')
            await b.type('Ella')
            await asyncio.sleep(1.5)
            await b.shot(f'{IMG}/search.png', selector='.search-modal-content', pad=4)
            await b.click('#search-close')
            await b.click('#search-btn')
            await b.ev("document.getElementById('search-input').value = ''")
            await b.ev("document.getElementById('search-input').focus()")
            await b.type('Race')
            await asyncio.sleep(1.5)
            await b.shot(f'{IMG}/search-race.png', selector='.search-modal-content', pad=4)

        # admin: race markers in the list, the marks-as-laid bar
        if want('admin'):
            await b.go(url, wait=1)
            await b.set_storage('adminPassword_1', 'admin123')
            await b.go(url, wait=2)
            await wait_loaded(b)
            await b.ev("toggleAdminMode(true)")
            await asyncio.sleep(2)
            await b.shot(f'{IMG}/admin-races.png', selector='#race-selector', pad=4)
            await b.click('#mark-edit-start')
            await asyncio.sleep(2)
            await b.shot(f'{IMG}/admin-markedit.png')
            await b.click('#mark-edit-cancel')
            await b.ev("toggleAdminMode(false)")
            await b.ev("localStorage.removeItem('adminPassword_1')")

        # phone
        if want('phone'):
            await b.size(390, 844, mobile=True, scale=2)
            await b.go(url.replace('&z=16', '&z=15.25') + '&graphs=speed', wait=2)
            await wait_loaded(b)
            await b.shot(f'{IMG}/phone.png')
            await b.click('#sidebar-toggle')
            await asyncio.sleep(1)
            await b.shot(f'{IMG}/phone-sheet.png')
            await b.size(1280, 800)

        # the wind page: today, and the weekly forecast
        if want('wind'):
            await b.size(1100, 800)
            await b.go(f'{BASE}/wind.html?eid=1', wait=4)
            await b.shot(f'{IMG}/wind-today.png', full=True)
            await b.go(f'{BASE}/wind.html?eid=1#weekly', wait=4)
            await b.shot(f'{IMG}/wind-weekly.png', selector='#weekly')
            await b.size(1280, 800)

        if b.errors:
            print('page errors:', *b.errors, sep='\n  ')
        print('dialogs:', b.dialogs)

    # smaller files (map imagery makes big PNGs)
    for f in os.listdir(IMG):
        if f.endswith('.png'):
            subprocess.run(['pngquant', '--quality', '40-85', '--force', '--ext', '.png', '--skip-if-larger',
                            os.path.join(IMG, f)], check=False)


asyncio.run(main())
