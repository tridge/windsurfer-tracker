#!/usr/bin/env python3
"""Screenshots for WebUI/docs/courses.html (Courses and marks).
Needs a fresh demo server: scripts/docs/demo_server.sh 47320
Run: timeout 600 python3 -u scripts/docs/shots_courses.py
"""
import asyncio, base64, json, os, shutil, subprocess, sys, urllib.request, urllib.error, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shots import Browser

PORT = 47320
BASE = f'http://127.0.0.1:{PORT}'
API = f'{BASE}/api/event/1'
PW = 'admin123'
R = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
IMG = os.path.join(R, 'WebUI/docs/img/courses')
ONLY = set(sys.argv[1:])        # optional: names of the steps to run


def api(method, path, body=None):
    req = urllib.request.Request(API + urllib.parse.quote(path), method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={'X-Admin-Password': PW, 'Content-Type': 'application/json'})
    try:
        return json.load(urllib.request.urlopen(req))
    except urllib.error.HTTPError as e:
        return {'error': e.code}


async def shot_in_view(b, path, selector, pad=0):
    """an element inside the viewport, without captureBeyondViewport (whose resize moves the map's controls)"""
    r = await b.ev(f"(()=>{{const e=document.querySelector({json.dumps(selector)});const b=e.getBoundingClientRect();"
                   "return [b.x,b.y,b.width,b.height]})()")
    clip = {'x': max(0, r[0] - pad), 'y': max(0, r[1] - pad), 'width': r[2] + 2 * pad, 'height': r[3] + 2 * pad, 'scale': 1}
    d = await b.cmd('Page.captureScreenshot', format='png', clip=clip)
    open(path, 'wb').write(base64.b64decode(d['data']))


def want(step):
    return not ONLY or step in ONLY


SLALOM = json.load(open(os.path.join(R, 'scripts/docs/course_slalom.json')))
COURSES_URL = f'{BASE}/courses.html?eid=1'


async def setup(b):
    """more fake courses: two from the page's own templates, a marathon, and one in the bin"""
    await b.go(COURSES_URL, wait=3)
    tpl = await b.ev("""(()=>{
        const c = {lat: -38.006, lng: 145.036};
        return {tri: templateCourse('triangle-port', c, 215), trap: templateCourse('trapezoid-starboard', {lat: -38.003, lng: 145.040}, 215)};
    })()""")
    tri = tpl['tri']
    tri['info'] = 'Saturday club racing\nFirst start 2:00 pm\nTwo laps: S12313F\nVHF channel 72'
    api('POST', '/admin/courses/Old practice', {'start': {'lat': -37.99, 'lon': 145.05}, 'marks': [{'lat': -37.985, 'lon': 145.045}],
                                                'finish': {'lat': -37.991, 'lon': 145.051}})
    api('DELETE', '/admin/courses/Old practice')
    api('POST', '/admin/courses/Bay Marathon', {
        'start': {'lat': -37.9965, 'lon': 145.062, 'pin': {'dist': 80, 'side': 'left'}},
        'marks': [{'lat': -38.004, 'lon': 145.030, 'comment': 'Yellow can'},
                  {'lat': -38.012, 'lon': 145.018, 'color': '#ef4444', 'rounding': 'port', 'comment': 'Red buoy'},
                  {'lat': -38.022, 'lon': 145.048}],
        'finish': {'lat': -37.998, 'lon': 145.066, 'pin': {'dist': 40, 'side': 'right'}}})
    api('POST', '/admin/courses/Trapezoid', tpl['trap'])
    api('POST', '/admin/courses/Triangle', tri)
    # Slalom last: the newest, and the live course
    api('POST', '/admin/courses/Slalom', SLALOM)
    api('POST', '/admin/course', SLALOM)


async def admin(b, on=True):
    await b.go(COURSES_URL, wait=1)
    if on:
        await b.set_storage('adminPassword_1', PW)
    else:
        await b.ev("localStorage.removeItem('adminPassword_1')")


async def main():
    os.makedirs(IMG, exist_ok=True)
    async with Browser(cdp_port=47325) as b:
        await b.size(1280, 800)
        await b.go(COURSES_URL, wait=2)
        await b.ev("localStorage.clear(); sessionStorage.clear()")
        if want('setup'):
            await setup(b)

        # ---- viewing (not admin) ----
        if want('view'):
            await admin(b, False)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("putAwayRaceInfo()")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/overview.png')
            await b.shot(f'{IMG}/info-box.png', selector='#courseInfoBox', pad=6)

        if want('phone'):
            await b.size(390, 844, mobile=True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("putAwayRaceInfo()")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/phone.png')
            await b.size(1280, 800)

        if want('raceinfo'):
            await admin(b, False)
            await b.ev("sessionStorage.clear()")
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.shot(f'{IMG}/race-info.png', selector='.raceinfo-ctl', pad=8)
            await b.ev("putAwayRaceInfo()")
            await admin(b, True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("openRaceInfo(); editRaceInfo()")
            await asyncio.sleep(1.5)
            await shot_in_view(b, f'{IMG}/race-info-edit.png', '#raceInfoPanel', pad=8)
            await b.ev("cancelRaceInfoEdit(); putAwayRaceInfo()")

        if want('menus'):
            await admin(b, True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("toggleMenu(); toggleMapSubmenu()")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/menu.png', selector='#menuPanel', pad=6)
            await b.ev("toggleMapSubmenu(); toggleWindSubmenu()")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/menu-wind.png', selector='#menuPanel', pad=6)
            await b.ev("toggleWindSubmenu(); toggleFeaturesSubmenu()")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/menu-features.png', selector='#featuresSubmenu', pad=4)
            await b.ev("toggleFeaturesSubmenu(); document.getElementById('menuPanel').classList.remove('visible')")

        # ---- admin ----
        if want('admin'):
            await admin(b, True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.shot(f'{IMG}/admin.png')
            # a mark's popup
            await b.ev("courseMarkers[2].openPopup()")
            await asyncio.sleep(0.8)
            await b.shot(f'{IMG}/mark-popup.png', selector='.leaflet-popup', pad=10)
            await b.ev("map.closePopup()")
            # edit dialogs
            for what, name in (("1", 'edit-mark'), ("'start'", 'edit-start'), ("'finish'", 'edit-finish')):
                await b.ev(f"showEditMark({what}, 'A')")
                await asyncio.sleep(0.5)
                await b.shot(f'{IMG}/{name}.png', selector='#editMarkOverlay .edit-user-dialog', pad=0)
                await b.ev("closeEditMark()")
            # mark order
            await b.ev("showMarkOrder()")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/mark-order.png', selector='#markOrderOverlay .edit-user-dialog', pad=0)
            await b.ev("closeMarkOrder()")
            # moving a mark: the preview follows the pointer
            xy = await b.ev("(()=>{const p=map.latLngToContainerPoint(courseMarkers[2].getLatLng());"
                            "const r=map.getContainer().getBoundingClientRect();return [p.x+r.left,p.y+r.top]})()")
            await b.ev("startMoveMark(1, 'A')")
            await asyncio.sleep(0.3)
            await b.cmd('Input.dispatchMouseEvent', type='mouseMoved', x=xy[0] - 50, y=xy[1] + 40)
            await asyncio.sleep(1)
            await b.shot(f'{IMG}/move-mark.png')
            await b.key('Escape', vk=27)
            await asyncio.sleep(0.5)

        if want('transform'):
            await admin(b, True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("map.setZoom(map.getZoom() - 1, {animate: false}); map.panBy([-160, -40], {animate: false})")
            await asyncio.sleep(0.5)
            await b.ev("showTransform(); for (const [id, v] of [['tfRotate', 25], ['tfRotateSlider', 25], ['tfScale', 120], ['tfScaleSlider', 120]])"
                       " document.getElementById(id).value = v; updateTransformPreview()")
            await asyncio.sleep(1)
            await b.shot(f'{IMG}/transform.png')
            await b.ev("closeTransform()")

        if want('restore'):
            await admin(b, True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("showRestore()")
            await asyncio.sleep(2)
            await b.shot(f'{IMG}/restore.png', selector='#restorePanel', pad=6)
            await b.ev("closeRestore()")

        if want('new'):
            await admin(b, True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("newCourse()")
            await b.type('Sunday triangle')
            await b.ev("document.getElementById('newCourseTemplate').value = 'triangle-starboard'")
            await asyncio.sleep(0.3)
            await b.shot(f'{IMG}/new-course.png', selector='#newCourseOverlay .edit-user-dialog', pad=0)
            await b.ev("closeNewCourse()")
            # Triangle: made from a template
            await b.go(f'{COURSES_URL}&course=Triangle', wait=5)
            await b.ev("putAwayRaceInfo()")
            await b.shot(f'{IMG}/template.png')

        if want('draw'):
            await admin(b, True)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("newCourse(); document.getElementById('newCourseName').value = 'Practice'; confirmNewCourse()")
            await asyncio.sleep(0.5)
            for x, y in ((760, 560), (560, 260), (900, 300), (800, 600)):
                await b.mouse(x, y)
                await asyncio.sleep(0.6)
            await b.cmd('Input.dispatchMouseEvent', type='mouseMoved', x=1000, y=700)
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/drawing.png')
            await b.ev("cancelDrawing()")

        # ---- info box, estimates ----
        if want('infomin'):
            await admin(b, False)
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("putAwayRaceInfo(); toggleInfoMin()")
            await asyncio.sleep(0.3)
            await b.shot(f'{IMG}/info-min.png', selector='#courseInfoBox', pad=6)
            await b.ev("toggleInfoMin()")

        # ---- printing (the print layout, not the browser's print dialog) ----
        if want('print'):
            await admin(b, False)
            await b.ev("sessionStorage.clear()")
            await b.go(f'{COURSES_URL}&course=Slalom', wait=5)
            await b.ev("void choosePrintOrient()")
            await asyncio.sleep(0.5)
            await b.shot(f'{IMG}/print-choice.png', selector='.print-choice > div', pad=0)
            await b.ev("closeChooser()")
            await b.ev("setPrintOrient('landscape'); enterPrint()")
            await asyncio.sleep(3)
            await b.shot(f'{IMG}/print-landscape.png', selector='#map')
            await b.ev("leavePrint()")
            await b.size(1280, 1100)
            await b.ev("setPrintOrient('portrait'); enterPrint()")
            await asyncio.sleep(3)
            await b.shot(f'{IMG}/print-portrait.png', selector='#map')
            await b.ev("leavePrint(); setPrintOrient('landscape')")
            await b.size(1280, 800)

        # ---- Mark Laying on a phone ----
        if want('marks'):
            await b.size(390, 844, mobile=True)
            await b.go(f'{BASE}/marks.html?eid=1&course=Slalom', wait=1)
            try:
                await b.cmd('Browser.grantPermissions', permissions=['geolocation'], origin=BASE)
            except Exception as e:
                print('grant', e)
            m1 = SLALOM['marks'][0]
            await b.cmd('Emulation.setGeolocationOverride', latitude=m1['lat'] - 0.0011, longitude=m1['lon'] + 0.0014, accuracy=4)
            await b.go(f'{BASE}/marks.html?eid=1&course=Slalom', wait=4)
            await b.ev("document.getElementById('startBtn') && !document.getElementById('startCard').classList.contains('hidden') && startTapped()")
            await asyncio.sleep(3)
            await b.shot(f'{IMG}/marks-compass.png')
            await b.ev("setMode('map')")
            await asyncio.sleep(4)
            await b.shot(f'{IMG}/marks-map.png')
            await b.ev("setMode('compass')")
            await b.size(1280, 800)

        print('dialogs', b.dialogs, 'errors', b.errors)
    # smaller files (lossy palette), if pngquant is installed
    if shutil.which('pngquant'):
        for f in os.listdir(IMG):
            if f.endswith('.png'):
                subprocess.run(['pngquant', '--force', '--skip-if-larger', '--quality=70-95', '--ext', '.png', os.path.join(IMG, f)])
    print('done')

asyncio.run(main())
