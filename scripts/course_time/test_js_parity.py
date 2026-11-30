#!/usr/bin/env python3
"""Check WebUI/js/course-time.js matches course_time_model.py: its embedded PARAMS equal
params.json, and it gives the same times for every course in a courses.json.
  test_js_parity.py params.json courses.json"""
import json, os, subprocess, sys
import course_time_model as M
HERE = os.path.dirname(os.path.abspath(__file__))
JS = os.path.join(HERE, '..', '..', 'WebUI', 'js', 'course-time.js')
P = json.load(open(sys.argv[1])); p = [P['vmg_slope'], *P['ratios'][1:]]
cs = json.load(open(sys.argv[2])); cs = cs.get('courses', cs)
cases = []
for n, c0 in cs.items():
    if not c0.get('start'): continue
    xy = M.Proj(c0['start']['lat'], c0['start']['lon'])
    for c in M.sub_courses(c0):
        legs, _ = M.course_legs(c, xy)
        for tws in (5, 10, 15, 21.5):
            for wf in (None, 0, 90, 200, 333):
                t, _ = M.course_time(p, legs, tws, legs[0][1] if wf is None else wf)
                cases.append(dict(name=n, legs=[dict(dist=d, bearing=b) for d, b in legs], tws=tws, wf=wf, py=t))
js = """const CT=require(%r);const cases=%s;
console.log(JSON.stringify({params:CT.PARAMS,t:cases.map(c=>CT.courseTime(c.legs,c.tws,c.wf).seconds)}));""" % (
    os.path.abspath(JS), json.dumps(cases))
out = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
fail = 0
for k, v in out['params'].items():
    if json.dumps(v) != json.dumps(P.get(k)) and v != P.get(k):
        print(f"PARAMS mismatch {k}: js {v} vs params.json {P.get(k)}"); fail += 1
bad = [(c['name'], c['tws'], c['wf'], c['py'], j) for c, j in zip(cases, out['t']) if abs(c['py']-j) > 1e-5*max(1, c['py'])]
print(f"{len(cases)} cases, {len(bad)} mismatches, {fail} param mismatches")
for b in bad[:10]: print(b)

# mark order parsing (named orders per division) matches CourseOrder.parseOrders
ORDERS = ['S12313F', 'S 1 2 10 F', '-,', '', 'S1F2', 'Div2: S123S1234SF Div3: S123S1234SF Div4: S123SF',
          'Open: S 1 2 4 Mixed: S1F', 'Div 2: S123F Div 3: S12F', 'Div2: S123F\nDiv3: S12F;Div4:S1F',
          '420: S12F; 29er: S1F', 'A: S12F a: S1F', 'A: S19F', ': S12F', 'Long: S12F Short:', '420: S12F 470: S1F',
          'Short: S 1 2 F  Long: S 1 2 10 3 F',
          'Div 2: S12F', 'Div2: S12F Div 3: S1F', 'A;Fleet: S1F', 'Div2: S12F Div', 'A: S12F\nB C: S1F',
          'A: S1F; B: S\u00b2F', 'Open: S 1\ufeff2 F; Junior: S1F', 'Open: S 1\x1c2 F; Junior: S1F', 'Open: S 1 2 4 F Mixed: S1F',
          'Div2: S12 Div3: S1F', '\ud800x: S1F', 'A: S1F; B: S\uff12F', '\U0001f1e6' * 13 + ': S1F', 'A: S 1 2 F B: S 1 F', 'X: S1F Y: S2F Z: S3F W: S1F V: S2F U: S3F T: S1F R: S2F Q: S3F',
          'Open: S2 Junior: S1F', 'A: S12\rB: S1F', 'A: S12\u2028B: S1F', 'A: S12\u2029B: S1F', 'A: S12\r\nB: S1F',
          '\udc00y: S1F', 'A: S1F; B\ud83d: S2F', '\U0001f600: S1F']
CO = os.path.join(HERE, '..', '..', 'WebUI', 'js', 'course-order.js')
js = """global.L={LayerGroup:{extend:()=>function(){}}};eval(require('fs').readFileSync(%r,'utf8')+';global.CO=CourseOrder');
const P=s=>%s.map(o=>{const r=CO.parseOrders(o,10,s);return r.orders?r.orders.map(x=>[x.name,x.seq]):null});
console.log(JSON.stringify([P(false),P(true)]));""" % (os.path.abspath(CO), json.dumps(ORDERS))
jo = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
obad = 0
for strict, js_res in zip((False, True), jo):
    for o, j in zip(ORDERS, js_res):
        py = M.parse_orders(o, 10, strict)
        py = [[n, s] for n, s in py] if py else None
        if py != j:
            print(f"order mismatch {o!r} strict={strict}: py {py} js {j}"); obad += 1
# expected outcomes, not just agreement
expect = {'Open: S2 Junior: S1F': [['Open', ['S', 2, 'F']], ['Junior', ['S', 1, 'F']]],
          'A: S12\u2028B: S1F': [['A', ['S', 1, 2, 'F']], ['B', ['S', 1, 'F']]],
          '\udc00y: S1F': None}
for o, want in expect.items():
    got = M.parse_orders(o, 10)
    got = [[n, s] for n, s in got] if got else None
    if got != want: print(f"order {o!r}: got {got} want {want}"); obad += 1
for o in ('Open: S2 Junior: S1F', 'Open: S 1 2 4 Mixed: S1F'):
    if M.parse_orders(o, 10, True) is not None: print(f"strict should reject {o!r}"); obad += 1
print(f"{2*len(ORDERS)} orders, {obad} mismatches")
sys.exit(1 if bad or fail or obad else 0)
