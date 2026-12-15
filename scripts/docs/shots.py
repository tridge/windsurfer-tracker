"""Headless Chrome over CDP for documentation screenshots.

    from shots import Browser
    async with Browser(cdp_port=47251) as b:       # its own Chrome
        await b.size(1280, 800)                      # or b.size(390, 844, mobile=True)
        await b.go('http://127.0.0.1:47250/event.html?eid=1', wait=4)
        await b.ev("document.querySelector('#x').click()")
        await b.shot('WebUI/docs/img/tracking/map.png')                 # whole viewport
        await b.shot('.../panel.png', selector='#panel', pad=8)          # one element
    (asyncio.run(main()))

Dialogs (alert/confirm/prompt) are accepted automatically and recorded in b.dialogs.
Admin mode: most pages remember the event admin password in localStorage
(e.g. event.html uses adminPassword_<eid>); b.set_storage(key, value) then reload. Check
each page's code for the key it uses, or log in through the page's own password prompt.
"""
import asyncio, json, subprocess, time, base64, urllib.request, tempfile, shutil, os
import websockets


class Browser:
    def __init__(self, cdp_port, width=1280, height=800):
        self.port = cdp_port; self.w = width; self.h = height
        self.dialogs = []; self.errors = []; self._n = 0

    async def __aenter__(self):
        self.dir = tempfile.mkdtemp(prefix='docchrome-', dir=os.environ.get('DOCS_WORK'))
        self.proc = subprocess.Popen(['google-chrome', '--headless=new', f'--remote-debugging-port={self.port}',
                                      f'--user-data-dir={self.dir}', f'--window-size={self.w},{self.h}',
                                      '--no-first-run', '--hide-scrollbars', 'about:blank'],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                tabs = json.load(urllib.request.urlopen(f'http://127.0.0.1:{self.port}/json')); break
            except Exception:
                time.sleep(0.2)
        url = [t for t in tabs if t['type'] == 'page'][0]['webSocketDebuggerUrl']
        self.ws = await websockets.connect(url, max_size=100_000_000)
        await self.cmd('Page.enable'); await self.cmd('Runtime.enable')
        await self.size(self.w, self.h)
        return self

    async def __aexit__(self, *a):
        await self.ws.close(); self.proc.kill(); self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def cmd(self, method, **params):
        self._n += 1; i = self._n
        await self.ws.send(json.dumps({'id': i, 'method': method, 'params': params}))
        while True:
            r = json.loads(await self.ws.recv())
            if r.get('id') == i:
                return r.get('result', r)
            m = r.get('method')
            if m == 'Page.javascriptDialogOpening':
                self.dialogs.append(r['params'].get('message', ''))
                await self.ws.send(json.dumps({'id': 10**9 + len(self.dialogs), 'method': 'Page.handleJavaScriptDialog',
                                               'params': {'accept': True, 'promptText': r['params'].get('defaultPrompt', '')}}))
            elif m == 'Runtime.exceptionThrown':
                d = r['params']['exceptionDetails']
                self.errors.append(d.get('exception', {}).get('description', d.get('text', ''))[:300])

    async def ev(self, js):
        r = await self.cmd('Runtime.evaluate', expression=js, awaitPromise=True, returnByValue=True)
        if 'exceptionDetails' in r:
            raise RuntimeError(r['exceptionDetails'].get('exception', {}).get('description', str(r['exceptionDetails'])))
        return r.get('result', {}).get('value')

    async def set_storage(self, key, value):
        await self.ev(f"localStorage.setItem({json.dumps(key)}, {json.dumps(value)})")

    async def size(self, w, h, mobile=False, scale=1):
        await self.cmd('Emulation.setDeviceMetricsOverride', width=w, height=h, deviceScaleFactor=scale, mobile=mobile)
        await self.cmd('Emulation.setTouchEmulationEnabled', enabled=mobile, maxTouchPoints=5)
        await asyncio.sleep(0.5)

    async def go(self, url, wait=3):
        await self.cmd('Page.navigate', url=url); await asyncio.sleep(wait)

    async def wait_for(self, js, timeout=15):
        t = time.time()
        while time.time() - t < timeout:
            if await self.ev(js):
                return True
            await asyncio.sleep(0.25)
        return False

    async def click(self, selector):
        """a real mouse click at the element's centre"""
        r = await self.ev(f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(!e)return null;"
                          "e.scrollIntoView({block:'center'});const b=e.getBoundingClientRect();return [b.x+b.width/2,b.y+b.height/2]})()")
        if not r:
            raise RuntimeError('no element ' + selector)
        await self.mouse(*r)

    async def mouse(self, x, y, button='left'):
        for t in ('mouseMoved', 'mousePressed', 'mouseReleased'):
            await self.cmd('Input.dispatchMouseEvent', type=t, x=x, y=y, button=button, clickCount=1)
        await asyncio.sleep(0.3)

    async def type(self, text):
        await self.cmd('Input.insertText', text=text)

    async def key(self, key, code=None, vk=0, text=None):
        p = dict(type='keyDown', key=key, code=code or key, windowsVirtualKeyCode=vk)
        if text: p['text'] = text
        await self.cmd('Input.dispatchKeyEvent', **p)
        await self.cmd('Input.dispatchKeyEvent', type='keyUp', key=key, code=code or key, windowsVirtualKeyCode=vk)

    async def shot(self, path, selector=None, pad=0, full=False):
        """PNG of the viewport, the whole page (full) or one element (selector, with padding)"""
        p = {'format': 'png'}
        if selector:
            b = await self.ev(f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(!e)return null;"
                              "const b=e.getBoundingClientRect();return [b.x+scrollX,b.y+scrollY,b.width,b.height]})()")
            if not b:
                raise RuntimeError('no element ' + selector)
            p['clip'] = {'x': max(0, b[0] - pad), 'y': max(0, b[1] - pad), 'width': b[2] + 2 * pad,
                         'height': b[3] + 2 * pad, 'scale': 1}
            p['captureBeyondViewport'] = True
        elif full:
            p['captureBeyondViewport'] = True
            m = await self.cmd('Page.getLayoutMetrics')
            c = m['cssContentSize']
            p['clip'] = {'x': 0, 'y': 0, 'width': c['width'], 'height': c['height'], 'scale': 1}
        r = await self.cmd('Page.captureScreenshot', **p)
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        open(path, 'wb').write(base64.b64decode(r['data']))
        return path
