// Course mark rounding order (course.order, e.g. "S12313F") and per-mark
// rounding (mark.rounding: 'port' = left, 'starboard' = right, 'both' = either
// direction; start.rounding for crossing the start line mid-race), shared by the
// course pages. start.roundMark: a mid-race S rounds the start mark itself (true) or
// the start pin ('pin') instead of crossing the line between them.
// finish.atStart: the finish line is laid from the start mark (the same boat), its pin
// turned from the start line.
// start.pin.mark / finish.pin.mark (1-based): the line's pin end is that mark of the course
// (a buoy that is also rounded); dist/side/skew are then kept to match, for older readers.
// routeLayer() needs Leaflet; uses wmmDeclination() from wmm.js for labels if loaded.
const CourseOrder = (() => {
    const EARTH_R = 6371000;
    const rad = Math.PI / 180;
    const MAX_PIN_M = 10000;  // longest start/finish line (pin.dist)
    const OFFSET_PX = 18;   // route offset from a mark
    const GAP_PX = 14;      // extra offset each time a pair of points is reused
    const FILLET_PX = 30;   // radius of the curve after passing a mark without rounding it

    const unwrapLon = (lon, ref) => lon + 360 * Math.round((ref - lon) / 360);

    const escHtml = s => String(s).replace(/[&<>"']/g, c =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    // Mark comment as HTML (escaped, newlines as <br>, optionally non-breaking spaces); null if none
    function commentHtml(text, nbsp) {
        if (text === undefined || text === null || text === '') return null;
        let h = escHtml(String(text).replace(/\n+$/, ''));
        if (nbsp) h = h.replace(/ /g, '&nbsp;');
        return h.replace(/\n/g, '<br>');
    }

    // colour of marks and pins without their own: the event's (Event Settings), else orange
    const DEFAULT_MARK_COLOR = '#f97316';
    let markColor = DEFAULT_MARK_COLOR;
    const safeColor = (c, dflt = markColor) => typeof c === 'string' && /^#[0-9a-f]{6}$/i.test(c) ? c : dflt;
    const COLOR_NAMES = { '#f97316': 'Orange', '#ef4444': 'Red', '#22c55e': 'Green', '#3b82f6': 'Blue', '#8b5cf6': 'Purple',
                          '#facc15': 'Yellow', '#ec4899': 'Pink', '#ffffff': 'White', '#111111': 'Black' };
    const colorName = c => COLOR_NAMES[String(c).toLowerCase()] || c;
    // the event's mark colour ('' or invalid: orange); true if it changed (redraw)
    function setMarkColor(c) {
        const v = safeColor(c, DEFAULT_MARK_COLOR).toLowerCase(), changed = v !== markColor;
        markColor = v;
        return changed;
    }
    // first choice of a colour <select> for a mark or pin, e.g. "Default (Yellow)"
    const defaultColorText = () => `Default (${colorName(markColor)})`;
    // Keep the event's mark colour current: now, every minute and when the page is shown
    // again; onChange() after it changes (to redraw); onEvent(event) after every lookup that
    // finds the event (its other settings)
    function watchEventColor(apiBase, eid, onChange, onEvent) {
        let busy = false;
        const check = () => {
            if (busy) return;
            busy = true;
            // bounded, so a stalled request doesn't stop later checks
            const ac = typeof AbortController === 'function' ? new AbortController() : null;
            const timer = ac ? setTimeout(() => ac.abort(), 30000) : null;
            fetch(`${apiBase}/api/events`, { cache: 'no-store', signal: ac ? ac.signal : undefined }).then(r => r.json()).then(d => {
                const ev = (d.events || []).find(e => e.eid === eid);
                if (ev && onEvent) onEvent(ev);
                if (ev && setMarkColor(ev.mark_color)) onChange();
            }).catch(() => { /* keep the colour known */ }).finally(() => { busy = false; if (timer) clearTimeout(timer); });
        };
        check();
        setInterval(check, 60000);
        document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
    }

    // --- multiple courses (A, B, C...) in one course file ---
    // Course A is the file itself; B, C... are course.extraCourses[0], [1]...
    // each with its own start/marks/finish/order.
    const MAX_COURSES = 6;
    const MAX_INFO = 4000;           // race information text (chars)
    const COURSE_COLORS = ['#ff6600', '#2563eb', '#9333ea', '#059669', '#db2777', '#ca8a04'];
    const letterOf = i => String.fromCharCode(65 + i);

    // [{letter, index, course, color}] for every course in the file
    function subCourses(course) {
        if (!course) return [];
        const extra = Array.isArray(course.extraCourses) ? course.extraCourses : [];
        return [course, ...extra].map((c, i) => ({ letter: letterOf(i), index: i, course: c, color: COURSE_COLORS[i % COURSE_COLORS.length] }));
    }

    function subCourse(course, letter) {
        const e = subCourses(course).find(x => x.letter === letter);
        return e ? e.course : null;
    }

    const courseCount = course => subCourses(course).length;

    // a course file with something to show: course A may have no start, or be empty, with B complete
    const hasContent = file => !!file && typeof file === 'object' && subCourses(file).some(({ course: c }) =>
        !!c && typeof c === 'object' && !!(c.start || c.finish || (Array.isArray(c.marks) && c.marks.length)));

    // Copy of one course without the file-level fields (other courses, server timestamps)
    function plainCourse(c) {
        const out = JSON.parse(JSON.stringify(c || {}));
        ['extraCourses', 'saved', 'updated', 'updated_iso'].forEach(k => delete out[k]);
        return out;
    }

    // File with course `letter` removed; later courses move up a letter
    function removeCourse(course, letter) {
        const subs = subCourses(course).filter(x => x.letter !== letter).map(x => plainCourse(x.course));
        const out = subs[0] || {};
        if (subs.length > 1) out.extraCourses = subs.slice(1);
        return out;
    }

    // A mark's label ("1a", "X", "XA", or "4" for the third mark of a course with no mark 3)
    // is shown, and typed in mark orders, in place of its number; orders are still stored
    // with numbers. A label doesn't start with S or F (the start and finish in an order)
    // and no other mark of the course goes by the same name (label or number).
    const LABEL_MAX = 4;
    const validLabel = l => typeof l === 'string' && /^[A-Za-z0-9]{1,4}$/.test(l) && !/^[SFsf]/.test(l);
    // names the marks would go by: label, else number
    const rawNames = ms => ms.map((m, i) => m && validLabel(m.label) ? m.label : String(i + 1));
    // names of a course's marks, in order (for typing and showing mark orders): a mark's
    // label, else its number. Labelled marks whose name another mark also goes by (a file
    // from elsewhere, or marks renumbered since) go by their numbers, until all differ.
    function markNames(course) {
        const ms = course && Array.isArray(course.marks) ? course.marks : [];
        const names = rawNames(ms);
        for (let changed = true; changed;) {
            changed = false;
            const count = new Map();
            names.forEach(n => count.set(n.toUpperCase(), (count.get(n.toUpperCase()) || 0) + 1));
            names.forEach((n, i) => {
                if (n !== String(i + 1) && count.get(n.toUpperCase()) > 1) { names[i] = String(i + 1); changed = true; }
            });
        }
        return names;
    }
    // the name mark num (1-based) goes by
    const markLabel = (course, num) => markNames(course)[num - 1] || String(num);
    // why a label can't be given to mark num, or null if it can ('' clears the label)
    function labelError(course, num, label) {
        if (label === '') return null;
        if (label.length > LABEL_MAX) return `A label is at most ${LABEL_MAX} letters or digits`;
        if (!/^[A-Za-z0-9]+$/.test(label)) return 'A label is letters and digits only, e.g. 4, 1a or XA';
        if (/^[SFsf]/.test(label)) return 'A label can\'t start with S or F (they are the start and finish in a mark order)';
        const names = rawNames(course && Array.isArray(course.marks) ? course.marks : []);
        const other = names.findIndex((n, i) => i !== num - 1 && n.toUpperCase() === label.toUpperCase());
        if (other < 0) return null;
        return names[other] === String(other + 1)
            ? `Mark ${other + 1} goes by ${other + 1}: give it a label first (e.g. its new number)`
            : `Mark ${other + 1} is already called ${names[other]}`;
    }

    // Mark name: "3" (or its label, given the course), "B3" when the file has more than one course
    const markName = (letter, num, multi, course) => {
        const n = course ? markLabel(course, num) : String(num);
        return multi ? `${letter}${n}` : n;
    };

    function metresNE(a, b) {
        return {
            north: (b.lat - a.lat) * rad * EARTH_R,
            east: (unwrapLon(b.lon, a.lon) - a.lon) * rad * EARTH_R * Math.cos(a.lat * rad)
        };
    }

    function distanceKm(a, b) {
        const dLat = (b.lat - a.lat) * rad, dLon = (b.lon - a.lon) * rad;
        const h = Math.sin(dLat / 2) ** 2 + Math.cos(a.lat * rad) * Math.cos(b.lat * rad) * Math.sin(dLon / 2) ** 2;
        return 6371 * 2 * Math.atan2(Math.sqrt(h), Math.sqrt(1 - h));
    }

    function bearingDeg(a, b) {
        const y = Math.sin((b.lon - a.lon) * rad) * Math.cos(b.lat * rad);
        const x = Math.cos(a.lat * rad) * Math.sin(b.lat * rad) -
                  Math.sin(a.lat * rad) * Math.cos(b.lat * rad) * Math.cos((b.lon - a.lon) * rad);
        return (Math.atan2(y, x) / rad + 360) % 360;
    }

    // Parse "S12313F" (or "S 1 2 10 F") into ['S', 1, 2, ..., 'F'].
    // S/F are added if missing. S may appear again mid-race (crossing the start
    // line, e.g. slalom "S123S1234F"); F only at the end.
    // names (markNames()): as typed by people, with marks' labels ("S-1a-2a-3-F", or
    // "S1a2a3F"); without, the stored form (mark numbers only).
    // Returns {seq} (null for blank) or {error}.
    const isLabelled = names => !!names && names.some((n, i) => n !== String(i + 1));
    // an order's words: split at separators, else by character, or (with labels) the
    // longest name at each point ("S1A2A3F" is S 1A 2A 3 F)
    function tokenize(s, names) {
        s = (s || '').toUpperCase().trim();
        if (/[\s,\-]/.test(s)) return s.split(/[\s,\-]+/).filter(t => t);
        if (!isLabelled(names)) return s.split('');
        const all = [...names.map(n => n.toUpperCase()), 'S', 'F'].sort((a, b) => b.length - a.length);
        const tokens = [];
        for (let i = 0; i < s.length;) {
            const t = all.find(n => s.startsWith(n, i)) || s[i];
            tokens.push(t);
            i += t.length;
        }
        return tokens;
    }

    function parse(str, numMarks, names) {
        const s = (str || '').toUpperCase().trim();
        if (!s) return { seq: null };
        const byName = names ? new Map(names.map((n, i) => [n.toUpperCase(), i + 1])) : null;
        const labelled = isLabelled(names);
        const tokens = tokenize(s, names);
        const seq = [];
        for (const t of tokens) {
            if (t === 'S' || t === 'F') { seq.push(t); continue; }
            if (byName && byName.has(t)) { seq.push(byName.get(t)); continue; }
            if (!/^\d+$/.test(t)) return { error: `"${t}" is not S, F or a mark ${labelled ? 'of this course' : 'number'}` };
            const n = parseInt(t, 10);
            if (n < 1 || n > numMarks) return { error: `Mark ${n} doesn't exist (course has ${numMarks})` };
            if (byName) return { error: `Mark ${n} is called ${names[n - 1]}` };
            seq.push(n);
        }
        if (seq[0] !== 'S') seq.unshift('S');
        if (seq[seq.length - 1] !== 'F') seq.push('F');
        for (let i = 0; i < seq.length; i++) {
            if (seq[i] === 'F' && i !== seq.length - 1) return { error: 'F must come last' };
            if (i > 0 && seq[i] === seq[i - 1])
                return { error: seq[i] === 'S' ? 'S repeated back to back'
                    : `Mark ${names ? names[seq[i] - 1] : seq[i]} repeated back to back` };
        }
        return { seq };
    }

    // names: as shown to people, with marks' labels (dashes between them when any name is
    // longer than a character, "S-1a-2a-3-F"); without, the stored form
    function format(seq, names) {
        if (isLabelled(names)) {
            // compact ("SXAF") only when every name in the course is one character: with longer
            // names (1a, XA, 12) it could read back as other marks
            const t = seq.map(k => typeof k === 'number' ? names[k - 1] || String(k) : k);
            return names.every(n => n.length === 1) ? t.join('') : t.join('-');
        }
        return seq.some(k => typeof k === 'number' && k > 9) ? seq.join(' ') : seq.join('');
    }

    // --- named orders, e.g. different courses for different divisions ---
    // "Div2: S123S1234SF Div3: S123S1234SF Div4: S123SF", or one "Name: ORDER" per line (or
    // separated by ';'). A name is one word (no spaces, ':' or ';'): the word just before a ':'.
    const MAX_ORDERS = 8, ORDER_NAME_MAX = 24;
    // a word of an order (not a name): numbers, S and F, or (names given) marks' labels
    const orderWord = (w, names) => /^[SF0-9,\-]+$/i.test(w) || (!!names && !parse(w, names.length, names).error);
    const trimSep = t => t.replace(/^[\s;]+|[\s;]+$/g, '');
    // an unpaired UTF-16 surrogate can't go in a URL (?order=) intact
    const loneSurrogate = t => /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?:^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(t);

    // -> {orders: null} (blank) | {orders: [{name, seq}]} (name null for a plain order) | {error}
    // strict (the Mark Order editor): on one line an order must end with F before the next
    // name. Stored strings are read leniently so ones saved before that rule keep working.
    // names: as typed by people (see parse)
    function parseOrders(str, numMarks, strict, names) {
        const s = (str || '').trim();
        if (!s) return { orders: null };
        if (!s.includes(':')) {
            const r = parse(s, numMarks, names);
            return r.error ? r : { orders: [{ name: null, seq: r.seq }] };
        }
        const pieces = s.split(':'), orders = [], seen = new Set();
        const spaced = n => ({ error: `Names can't contain spaces: "${n}"` });
        let name = trimSep(pieces[0]);
        if (/[\s;]/.test(name)) return spaced(name.replace(/[\s;]+/g, ' '));
        for (let i = 1; i < pieces.length; i++) {
            let body = pieces[i], next = null;
            if (i < pieces.length - 1) {
                // the next name is the last word before the ':'
                const m = body.match(/^([\s\S]*?)([^\s;]*)[\s;]*$/);
                body = m[1]; next = m[2];
                const words = trimSep(body).split(/[\s;]+/), explicit = /[;\n\r\u2028\u2029][\s;]*$/.test(body);
                if (words.length > 1 && !orderWord(words[words.length - 1], names) && !explicit)
                    return spaced(`${words[words.length - 1]} ${next}`);
                // on one line the order must end at F, so where it stops and the next name starts is clear
                const toks = tokenize(trimSep(body), names);
                if (strict && !explicit && toks[toks.length - 1] !== 'F' && trimSep(body))
                    return { error: `${name || '?'}: end the order with F before "${next}:" (or put each order on its own line)` };
            } else {
                // still typing the next name: "Div2: S12F Div4"
                const words = trimSep(body).split(/[\s;]+/), last = words[words.length - 1];
                if (words.length > 1 && !orderWord(last, names)) return { error: `"${last}" needs a ":" and its order` };
            }
            if (!name) return { error: 'Missing name before ":"' };
            if (loneSurrogate(name)) return { error: `Name "${name}" has an invalid character` };
            if (name.length > ORDER_NAME_MAX) return { error: `Name "${name.slice(0, ORDER_NAME_MAX)}…" is too long (max ${ORDER_NAME_MAX})` };
            if (seen.has(name.toLowerCase())) return { error: `"${name}" is used twice` };
            seen.add(name.toLowerCase());
            const bd = trimSep(body);
            if (!bd) return { error: `${name}: no order given` };
            const r = parse(bd, numMarks, names);
            if (r.error) return { error: `${name}: ${r.error}` };
            orders.push({ name, seq: r.seq });
            if (orders.length > MAX_ORDERS) return { error: `At most ${MAX_ORDERS} orders` };
            name = next;
        }
        return { orders };
    }

    // Stored form: a plain order as before, named orders one "Name: ORDER" per line
    // names: as shown to people (see format)
    function formatOrders(orders, names) {
        if (!orders || !orders.length) return '';
        if (orders.length === 1 && !orders[0].name) return format(orders[0].seq, names);
        return orders.map(o => `${o.name}: ${format(o.seq, names)}`).join('\n');
    }

    // Parsed orders of a course, or null if none/invalid
    function orderList(course) {
        if (!course || !course.order) return null;
        return parseOrders(course.order, course.marks ? course.marks.length : 0).orders || null;
    }

    const sameName = (a, b) => !!a && !!b && a.toLowerCase() === b.toLowerCase();

    // The route chosen for a view made by forRoute() (a course file can't set it)
    const routeOf = new WeakMap();

    // The order a course is drawn with: the one named by forRoute(), else the first
    function pickOrder(course) {
        const os = orderList(course);
        if (!os) return null;
        const want = routeOf.get(course);
        return os.find(o => sameName(o.name, want)) || os[0];
    }

    // Names to choose between across every course in the file (first seen first);
    // [] unless some course has more than one order
    function orderNames(course) {
        const names = [];
        for (const s of subCourses(course)) {
            const os = orderList(s.course);
            if (!os || os.length < 2) continue;
            os.forEach(o => { if (!names.some(n => sameName(n, o.name))) names.push(o.name); });
        }
        return names;
    }

    // The name a page's choice resolves to for a course file: the matching name
    // (case-insensitive), else the file's first name; null if there's nothing to choose
    function resolveOrder(course, chosen) {
        const names = orderNames(course);
        return names.find(n => sameName(n, chosen)) || names[0] || null;
    }

    // View of a course file (all its courses) drawn with the order the page's choice resolves
    // to; courses without that name use their first order. For display only: never save it.
    function forRoute(course, chosen) {
        const name = course ? resolveOrder(course, chosen) : null;
        if (!name) return course;
        const view = c => {
            const v = Object.assign({}, c);
            routeOf.set(v, name);
            return v;
        };
        const out = view(course);
        if (Array.isArray(course.extraCourses)) out.extraCourses = course.extraCourses.map(view);
        return out;
    }

    // Name of the order a course is drawn with (null for a plain order)
    const routeName = course => { const o = pickOrder(course); return o ? o.name : null; };

    // Custom order of a course as keys (the chosen named order), or null if none/invalid
    function keys(course) {
        const o = pickOrder(course);
        return o ? o.seq : null;
    }

    // Visiting sequence on the raw mark positions (no pin lines applied).
    // first: use the first order whatever is chosen (the physical start/finish lines)
    function rawSequence(course, first) {
        const nm = course.marks ? course.marks.length : 0;
        const os = first ? orderList(course) : null;
        let ks = first ? (os ? os[0].seq : null) : keys(course);
        if (!ks) {
            ks = [];
            if (course.start) ks.push('S');
            for (let i = 1; i <= nm; i++) ks.push(i);
            if (course.finish) ks.push('F');
        }
        const fin = finishPoint(course);
        return ks.map(k => k === 'S' ? { key: k, pt: course.start, mark: null }
                         : k === 'F' ? { key: k, pt: fin, mark: null }
                         : { key: k, pt: course.marks[k - 1], mark: k - 1 })
                 .filter(e => e.pt);
    }

    // the 1-based mark that is the pin end of the start ('S') or finish ('F') line, or 0
    function pinMarkNum(course, which) {
        const pt = course && (which === 'S' ? course.start : course.finish);
        const n = pt && isObj(pt.pin) ? pt.pin.mark : undefined;
        const m = Number.isInteger(n) && n >= 1 && Array.isArray(course.marks) ? course.marks[n - 1] : null;
        return m && isNum(m.lat) && isNum(m.lon) ? n : 0;
    }
    // the start/finish has a pin end (a distance or a mark)
    const hasPin = (course, which) => {
        const pt = course && (which === 'S' ? course.start : course.finish);
        return !!(pt && pt.pin && (pt.pin.dist > 0 || pinMarkNum(course, which)));
    };
    // what a mid-race S rounds instead of crossing the start line: 'mark', 'pin' or null
    const startRounds = course => !hasPin(course, 'S') ? null
        : course.start.roundMark === true ? 'mark' : course.start.roundMark === 'pin' ? 'pin' : null;
    const roundsStartMark = course => !!startRounds(course);
    // finish line from the start mark: the finish at the start's position
    const finishAtStart = course => !!(course.finish && course.finish.atStart === true && course.start);
    function finishPoint(course) {
        const f = course.finish;
        return f && finishAtStart(course) ? Object.assign({}, f, { lat: course.start.lat, lon: course.start.lon }) : f;
    }
    // store the start's position in each finish laid from it (for readers that don't know)
    // and the dist/side/skew of each pin that is a mark
    function syncFinish(course) {
        for (const sc of subCourses(course)) {
            const c = sc.course;
            if (finishAtStart(c)) { c.finish.lat = c.start.lat; c.finish.lon = c.start.lon; }
            for (const w of ['S', 'F']) {
                if (!pinMarkNum(c, w)) continue;
                const pl = pinLine(c, w), pin = (w === 'S' ? c.start : c.finish).pin;
                if (pl) pinToPoint(c, w, pl.pin, true);
                else { delete pin.dist; delete pin.side; delete pin.skew; }   // no line, as drawn
            }
        }
        return course;
    }

    // Start/finish line with a pin: course.start.pin / course.finish.pin = {dist (m), side, skew}.
    // The pin lies square to the first leg (start) or last leg (finish); left/right is
    // looking from the start towards the next mark, or from the finish towards the
    // previous mark. skew (optional, degrees, -90..90) turns the line clockwise from square.
    // Returns {mark, pin, mid, face, nb} or null; face: unit {north, east} from mid to the
    // neighbour nb (the point the leg is sailed to/from).
    // finish.atStart: the finish pin is turned from the start line instead (side and skew
    // as the start pin's: the same settings give the same line).
    function pinLine(course, which) {
        const pt = which === 'S' ? course.start : finishPoint(course);
        const pm = pinMarkNum(course, which);
        if (!pt || !pt.pin || !(pm || pt.pin.dist > 0)) return null;
        const nb = neighbour(course, which, pt);
        if (pm) {
            // the pin end is a mark: the leg is sailed to/from the line's middle
            const m = course.marks[pm - 1], pin = { lat: m.lat, lon: unwrapLon(m.lon, pt.lon) };
            const l = metresNE(pt, pin);
            if (!(Math.hypot(l.north, l.east) > 0.5)) return null;
            const mid = { lat: (pt.lat + pin.lat) / 2, lon: (pt.lon + pin.lon) / 2 };
            const sq = Math.hypot(l.north, l.east);
            let face = { north: -l.east / sq, east: l.north / sq };        // square to the line
            if (nb) {
                const f = metresNE(mid, nb), fl = Math.hypot(f.north, f.east);
                if (fl > 0.5) face = { north: f.north / fl, east: f.east / fl };
            }
            return { mark: pt, pin, mid, face, nb, pinMark: pm };
        }
        const sgn = pt.pin.side === 'right' ? 1 : -1;            // right of facing (n,e) is (-e,n)
        const sk = isNum(pt.pin.skew) ? pt.pin.skew * rad : 0, cs = Math.cos(sk), sn = Math.sin(sk);
        const dir = phi => {                                     // mark -> pin, unit
            const fn = Math.cos(phi), fe = Math.sin(phi), qn = sgn * -fe, qe = sgn * fn;
            return { n: qn * cs - qe * sn, e: qn * sn + qe * cs };
        };
        const at = (u, d) => ({ lat: pt.lat + (u.n * d / EARTH_R) / rad, lon: pt.lon + (u.e * d / (EARTH_R * Math.cos(pt.lat * rad))) / rad });
        if (which === 'F' && finishAtStart(course)) {
            const ref = startLineFacing(course);
            if (ref === null) return null;
            const pin = at(dir(ref), pt.pin.dist);
            const mid = { lat: (pt.lat + pin.lat) / 2, lon: (pt.lon + unwrapLon(pin.lon, pt.lon)) / 2 };
            let face = { north: Math.cos(ref), east: Math.sin(ref) };
            if (nb) {
                const f = metresNE(mid, nb), fl = Math.hypot(f.north, f.east);
                if (fl > 0.5) face = { north: f.north / fl, east: f.east / fl };
            }
            return { mark: pt, pin, mid, face, nb, ref };
        }
        if (!nb) return null;
        // The leg is sailed from/to the middle of the line, so the line is square (plus skew)
        // to the direction phi from its middle to the neighbour, and the middle depends on
        // phi: solve phi = bearing(neighbour - middle(phi)) in metres around the mark.
        const b = metresNE(pt, nb), half = pt.pin.dist / 2;
        const wrap = a => Math.atan2(Math.sin(a), Math.cos(a));
        const resid = phi => { const u = dir(phi); return wrap(Math.atan2(b.east - half * u.e, b.north - half * u.n) - phi); };
        const phi0 = Math.atan2(b.east, b.north);
        let phi = phi0, ok = false;
        for (let k = 0; k < 30 && !ok; k++) {                    // converges fast for normal lines
            const r = resid(phi);
            phi = wrap(phi + r);
            ok = Math.abs(r) < 1e-10;
        }
        if (!ok) {
            // long line on a short leg: bracket the roots and take the one nearest the mark's own bearing
            const N = 360, roots = [];
            let pa = phi0 - Math.PI, ra = resid(pa);
            for (let k = 1; k <= N; k++) {
                const pb = phi0 - Math.PI + 2 * Math.PI * k / N, rb = resid(pb);
                if (ra === 0 || (ra < 0) !== (rb < 0) && Math.abs(ra - rb) < Math.PI) {
                    let lo = pa, hi = pb, rl = ra;
                    for (let it = 0; it < 60; it++) {
                        const m = (lo + hi) / 2, rm = resid(m);
                        if ((rm < 0) === (rl < 0)) { lo = m; rl = rm; } else hi = m;
                    }
                    roots.push((lo + hi) / 2);
                }
                pa = pb; ra = rb;
            }
            if (!roots.length) return null;
            phi = roots.reduce((x, y) => Math.abs(wrap(y - phi0)) < Math.abs(wrap(x - phi0)) ? y : x);
        }
        const u = dir(phi), dn = u.n * pt.pin.dist, de = u.e * pt.pin.dist;
        const pin = {
            lat: pt.lat + (dn / EARTH_R) / rad,
            lon: pt.lon + (de / (EARTH_R * Math.cos(pt.lat * rad))) / rad
        };
        const mid = { lat: (pt.lat + pin.lat) / 2, lon: (pt.lon + unwrapLon(pin.lon, pt.lon)) / 2 };
        const face = { north: Math.cos(phi), east: Math.sin(phi) };
        if (!pin) return null;
        return { mark: pt, pin, mid, face, nb };
    }

    // The point a start/finish line is laid square to: the nearest point along the
    // course (first order) that isn't on top of it; before the finish, a start visit is
    // the middle of the start line, or what a mid-race S rounds
    function neighbour(course, which, pt) {
        // the line is laid once: square to the first order's legs, whichever order is drawn
        const seq = rawSequence(course, true);
        const i = which === 'S' ? seq.findIndex(e => e.key === 'S') : seq.map(e => e.key).lastIndexOf('F');
        if (i < 0) return null;
        let sp;
        for (let j = which === 'S' ? i + 1 : i - 1; j >= 0 && j < seq.length; j += which === 'S' ? 1 : -1) {
            let q = seq[j].pt;
            if (which === 'F' && seq[j].key === 'S') {
                const what = j > 0 ? startRounds(course) : null;
                if (what !== 'mark') {
                    if (sp === undefined) sp = pinLine(course, 'S');
                    if (sp) q = what === 'pin' ? sp.pin : sp.mid;
                }
            }
            const d = metresNE(pt, q);
            if (Math.hypot(d.north, d.east) > 0.5) return q;
        }
        return null;
    }

    // bearing (radians) a finish laid from the start mark is turned from: the start line's
    // facing (towards the first leg), or the first leg's own without a start pin
    function startLineFacing(course) {
        const sp = pinLine(course, 'S');
        if (sp) return Math.atan2(sp.face.east, sp.face.north);
        const nb = course.start && neighbour(course, 'S', course.start);
        if (!nb) return null;
        const d = metresNE(course.start, nb);
        return Math.atan2(d.east, d.north);
    }

    // "50 m left", plus the skew when the line isn't square to its leg; "mark 4" (course
    // given) when the pin end is a mark
    function pinText(pin, course, which) {
        if (!pin) return '';
        const pm = course ? pinMarkNum(course, which) : 0;
        if (pm) return `mark ${markLabel(course, pm)}`;
        const sk = isNum(pin.skew) ? Math.round(pin.skew) : 0;
        return `${Math.round(pin.dist)} m ${pin.side === 'right' ? 'right' : 'left'}` +
               (sk ? `, ${Math.abs(sk)}° ${sk > 0 ? 'clockwise' : 'anticlockwise'} from square` : '');
    }

    // Move a start/finish pin to latlng keeping the middle of the line where it is: the
    // mark moves to the opposite end, and dist/side/skew change. opts.keepMark: the mark
    // stays put instead (the line turns about the mark); opts.noSnap: no snapping to square.
    // Returns false if it can't.
    function movePinTo(course, which, latlng, opts = {}) {
        const pt = which === 'S' ? course.start : course.finish;
        const pl = pinLine(course, which);
        if (!pl || !pl.face || pl.pinMark) return false;     // a mark pin moves with its mark
        if (which === 'F' && finishAtStart(course)) return moveStartFinishPin(course, pl, latlng, opts);
        const M = opts.keepMark ? pt : pl.mid;
        const P = { lat: latlng.lat, lon: unwrapLon(latlng.lng !== undefined ? latlng.lng : latlng.lon, M.lon) };
        const h = metresNE(M, P), half = opts.keepMark ? Math.hypot(h.north, h.east) / 2 : Math.hypot(h.north, h.east);
        if (!(half >= 0.5)) return false;
        // left-square direction for this leg (seen from the new middle), then the pin's
        // bearing from it (clockwise +)
        let face = pl.face;
        if (opts.keepMark) {
            const nm = { lat: M.lat + (h.north / 2 / EARTH_R) / rad,
                         lon: M.lon + (h.east / 2 / (EARTH_R * Math.cos(M.lat * rad))) / rad };
            const f = metresNE(nm, pl.nb), fl = Math.hypot(f.north, f.east);
            if (!(fl > 0.5)) return false;
            face = { north: f.north / fl, east: f.east / fl };
        }
        const ln = face.east, le = -face.north;
        let a = (Math.atan2(h.east, h.north) - Math.atan2(le, ln)) / rad;
        a = ((a + 540) % 360) - 180;
        // within 2° of square snaps to square, so a skewed line can be put back
        const off = opts.noSnap ? 0 : Math.abs(a) < 2 ? a : Math.abs(a) > 178 ? ((a + 360) % 360) - 180 : 0;
        if (off) {
            const c = Math.cos(-off * rad), s = Math.sin(-off * rad), n = h.north, e = h.east;
            h.north = n * c - e * s; h.east = n * s + e * c;
            a -= off;
        }
        const mark = opts.keepMark ? { lat: pt.lat, lon: pt.lon } : {
            lat: M.lat - (h.north / EARTH_R) / rad,
            lon: M.lon - (h.east / (EARTH_R * Math.cos(M.lat * rad))) / rad
        };
        let side = 'left';
        if (Math.abs(a) > 90) { side = 'right'; a = ((a + 360) % 360) - 180; }
        const dist = Math.round(2 * half * 10) / 10;
        if (dist > MAX_PIN_M) return false;
        const old = { lat: pt.lat, lon: pt.lon, pin: { ...pt.pin } };
        pt.lat = +mark.lat.toFixed(7);
        pt.lon = +(((mark.lon + 540) % 360) - 180).toFixed(7);
        pt.pin.dist = dist;
        pt.pin.side = side;
        const sk = Math.round(a * 10) / 10;
        if (sk) pt.pin.skew = sk; else delete pt.pin.skew;
        // the line is rebuilt from the leg; refuse a move it can't reproduce (a line long
        // and steeply angled for its leg), rather than save something else
        const k = opts.keepMark ? 1 : 2;
        const want = { lat: mark.lat + k * (h.north / EARTH_R) / rad,
                       lon: mark.lon + k * (h.east / (EARTH_R * Math.cos(M.lat * rad))) / rad };
        const now = pinLine(course, which), tol = Math.max(0.5, dist * 0.01);
        const miss = q => { const d = metresNE(q, want); return Math.hypot(d.north, d.east); };
        if (!now || miss(now.pin) > tol) {
            pt.lat = old.lat; pt.lon = old.lon; pt.pin = old.pin;
            return false;
        }
        return true;
    }

    // A finish pin laid from the start mark: the mark stays, the pin turns from the start line
    function moveStartFinishPin(course, pl, latlng, opts) {
        const pt = course.finish, M = pl.mark;
        const P = { lat: latlng.lat, lon: unwrapLon(latlng.lng !== undefined ? latlng.lng : latlng.lon, M.lon) };
        const h = metresNE(M, P), dist = Math.round(Math.hypot(h.north, h.east) * 10) / 10;
        if (!(dist >= 1) || dist > MAX_PIN_M) return false;
        // bearing from the start line's facing: right of it is (0, 180)
        let a = (Math.atan2(h.east, h.north) - pl.ref) / rad;
        a = ((a + 540) % 360) - 180;
        const side = a >= 0 ? 'right' : 'left';
        let sk = side === 'right' ? a - 90 : a + 90;
        if (!opts.noSnap && Math.abs(sk) < 2) sk = 0;       // near square snaps to square
        sk = Math.round(sk * 10) / 10;
        pt.pin.dist = dist;
        pt.pin.side = side;
        if (sk) pt.pin.skew = sk; else delete pt.pin.skew;
        return true;
    }

    // Put the pin of a start/finish line at pos as dist/side/skew; keepMark: keep pin.mark
    // too. 'exact', or 'approx' when the line, laid from its leg, doesn't reach pos.
    function pinToPoint(course, which, pos, keepMark) {
        const pt = which === 'S' ? course.start : course.finish;
        if (!pt || !pt.pin) return false;
        const old = pt.pin, atStart = which === 'F' && finishAtStart(course), base = atStart ? course.start : pt;
        const d = metresNE(base, pos), len = Math.hypot(d.north, d.east);
        const pin = { side: 'left' };
        if (old.color !== undefined) pin.color = old.color;
        pt.pin = pin;
        // the line is square (plus skew) to the bearing from its middle to the neighbour, or
        // (from the start boat) turned from the start line's facing
        let ref = null;
        if (atStart) ref = startLineFacing(course);
        else {
            const nb = neighbour(course, which, base);
            if (nb) {
                const mid = { lat: (base.lat + pos.lat) / 2, lon: (base.lon + unwrapLon(pos.lon, base.lon)) / 2 };
                const f = metresNE(mid, nb);
                if (Math.hypot(f.north, f.east) > 0.5) ref = Math.atan2(f.east, f.north);
            }
        }
        let a = 0;
        if (ref !== null) {
            // angle from the left-square direction (bearing ref - 90°), clockwise +
            a = (Math.atan2(d.east, d.north) - ref) / rad + 90;
            a = ((a + 540) % 360) - 180;
            if (Math.abs(a) > 90) { pin.side = 'right'; a = ((a + 360) % 360) - 180; }
        }
        // to 0.1 m and 0.1°, or finer where that misses (a line nearly unsolvable for its leg)
        // (keeping the closest drawable one)
        const tol = Math.max(0.5, len * 0.01);
        let miss = Infinity, best = null;
        for (const k of [10, 1000]) {
            pin.dist = Math.max(1 / k, Math.min(MAX_PIN_M, Math.round(len * k) / k));
            const sk = Math.round(a * k) / k;
            if (sk) pin.skew = sk; else delete pin.skew;
            const now = pinLine(course, which);
            const e = now ? Math.hypot(metresNE(now.pin, pos).north, metresNE(now.pin, pos).east) : Infinity;
            if (e < miss) { miss = e; best = { dist: pin.dist, skew: pin.skew }; }
            if (miss <= tol) break;
        }
        if (best) { pin.dist = best.dist; if (best.skew) pin.skew = best.skew; else delete pin.skew; }
        if (keepMark && old.mark !== undefined) pt.pin.mark = old.mark;
        return miss <= tol ? 'exact' : 'approx';
    }
    // why a course's pins that are marks can't make lines (a mark on top of the line's
    // other end), or ''
    function pinClash(course) {
        for (const sc of subCourses(course))
            for (const w of ['S', 'F']) {
                const c = sc.course, n = pinMarkNum(c, w);
                if (!n) continue;
                const base = w === 'S' || finishAtStart(c) ? c.start : c.finish;
                if (distanceKm(base, c.marks[n - 1]) * 1000 <= 0.5)
                    return `Mark ${markLabel(c, n)} would be on top of the ${w === 'S' ? 'start' : 'finish'} mark it makes a line with`;
            }
        return '';
    }
    // Keep the pins that are marks pointing at them when marks are renumbered:
    // fn(old 1-based number) -> new number, or 0 for a mark going away. Returns fix(),
    // to call once the marks have changed: the pins of marks gone stay where they were
    // (as distances); fix() returns the lines ('start'/'finish') that couldn't be exact.
    function renumberPins(course, fn) {
        const pending = [];
        for (const w of ['S', 'F']) {
            const pt = w === 'S' ? course.start : course.finish;
            if (!pt || !pt.pin || pt.pin.mark === undefined) continue;
            const pl = pinLine(course, w);
            const n = Number.isInteger(pt.pin.mark) ? fn(pt.pin.mark) : 0;
            if (n) { pt.pin.mark = n; continue; }
            // a pin mark on its line's other end has no line to keep (its dist/side are stale)
            if (pl) { delete pt.pin.mark; pending.push({ w, pt, pos: { lat: pl.pin.lat, lon: pl.pin.lon } }); }
            else delete pt.pin;
        }
        // messages for the lines that couldn't be kept as they were
        return () => pending.filter(p => p.pt === (p.w === 'S' ? course.start : course.finish) && p.pt.pin).map(p => {
            const name = p.w === 'S' ? 'start' : 'finish';
            const base = p.w === 'F' && finishAtStart(course) ? course.start : p.pt;
            if (distanceKm(base, p.pos) * 1000 <= 0.5) {      // e.g. the pin mark became the start boat
                delete p.pt.pin;
                return `The ${name} line's pin mark is now its ${p.w === 'F' && finishAtStart(course) ? 'start boat' : `${name} mark`}, so the line was removed: check the ${name}`;
            }
            return pinToPoint(course, p.w, p.pos, false) === 'exact' ? ''
                : `The ${name} pin couldn't stay exactly where the mark was: check the line`;
        }).filter(x => x);
    }

    // Visiting sequence: [{key, pt, mark}] where mark is the 0-based mark index or null.
    // A start/finish with a pin is represented by the middle of its line.
    function sequence(course) {
        const seq = rawSequence(course);
        for (const which of ['S', 'F']) {
            const pl = pinLine(course, which);
            if (!pl) continue;
            const what = which === 'S' ? startRounds(course) : null;
            seq.forEach((e, i) => {
                if (e.key !== which) return;
                if (which === 'S' && i > 0 && what) { if (what === 'pin') e.pt = pl.pin; }   // rounded, not crossed
                else e.pt = pl.mid;
            });
        }
        return seq;
    }

    // Dotted start/finish lines and pin markers for a course (not yet added to a map).
    // opts.ref: longitude the rest of the course is drawn around (default each line's own mark)
    function pinLayers(course, opts = {}) {
        const layers = [];
        for (const which of ['S', 'F']) {
            const pl = pinLine(course, which);
            if (!pl) continue;
            const ref = opts.ref !== undefined ? opts.ref : pl.mark.lon;
            layers.push(L.polyline([[pl.mark.lat, unwrapLon(pl.mark.lon, ref)], [pl.pin.lat, unwrapLon(pl.pin.lon, ref)]], {
                color: which === 'S' ? '#16a34a' : '#111827', weight: 3, opacity: 0.9,
                dashArray: '2, 7', lineCap: 'round', interactive: false
            }));
            if (pl.pinMark) continue;                     // the mark has its own icon
            const fill = safeColor(pl.mark.pin.color);  // pin.color: optional #rrggbb, default the event's
            layers.push(L.circleMarker([pl.pin.lat, unwrapLon(pl.pin.lon, ref)], {
                radius: 6, color: darkenColor(fill), weight: 2, fillColor: fill, fillOpacity: 1,
                interactive: opts.interactive !== false
            }).bindPopup(`<div style="text-align:center"><strong>${which === 'S' ? 'Start' : 'Finish'} pin</strong><br>` +
                         `<small>${pinText(pl.mark.pin)}</small>` +
                         (typeof opts.pinButtons === 'function' ? opts.pinButtons(which) : '') + '</div>'));
        }
        return layers;
    }

    // Legs sailed into a point ('S', 'F' or a 1-based mark number), following the order:
    // [{from: key, km, startMark}], one per distinct previous point; startMark: from a
    // mid-race S that rounds the start mark (start.roundMark), not the start line
    function incomingLegs(course, key) {
        const seq = sequence(course), out = [], rm = roundsStartMark(course);
        for (let i = 1; i < seq.length; i++) {
            const from = seq[i - 1].key, startMark = from === 'S' && rm && i > 1;
            if (seq[i].key !== key || out.some(o => o.from === from && o.startMark === startMark)) continue;
            out.push({ from, km: distanceKm(seq[i - 1].pt, seq[i].pt), startMark });
        }
        return out;
    }

    // Popup lines for the legs sailed into a point, e.g. "From mark 2: 0.85 km / 0.46 nm"
    function incomingLegsHtml(course, key, letter, multi) {
        const legs = incomingLegs(course, key);
        const both = legs.some(l => l.startMark) && legs.some(l => l.from === 'S' && !l.startMark);
        const rounded = startRounds(course) === 'pin' ? 'start pin' : 'start mark';
        const name = l => l.from === 'S' ? (l.startMark ? rounded : both ? 'start line' : 'start')
            : l.from === 'F' ? 'finish' : `mark ${markName(letter, l.from, multi, course)}`;
        return legs.map(l =>
            `<br><small>From ${name(l)}: ${l.km.toFixed(2)} km / ${(l.km / 1.852).toFixed(2)} nm</small>`).join('');
    }

    // Course length in km following the order
    function lengthKm(course) {
        if (!course || !course.start || !course.finish) return 0;
        const pts = sequence(course).map(e => e.pt);
        let km = 0;
        for (let i = 0; i + 1 < pts.length; i++) km += distanceKm(pts[i], pts[i + 1]);
        return km;
    }

    // Auto rounding side from the net turn at the marks: left = port
    function autoSide(seq) {
        let turn = 0;
        for (let i = 1; i + 1 < seq.length; i++) {
            if (seq[i].mark === null) continue;
            const a = metresNE(seq[i - 1].pt, seq[i].pt), b = metresNE(seq[i].pt, seq[i + 1].pt);
            turn += Math.atan2(a.east * b.north - a.north * b.east, a.east * b.east + a.north * b.north);
        }
        return turn >= 0 ? 'port' : 'starboard';
    }

    // Roundings: 'port' (left), 'starboard' (right), or either direction: 'both-port' /
    // 'both-starboard' (drawn going left / right) and 'both' (drawn the natural way)
    const ROUNDINGS = ['port', 'starboard', 'both', 'both-port', 'both-starboard'];
    const isBoth = r => r === 'both' || r === 'both-port' || r === 'both-starboard';
    // side a rounding is drawn: +1 port, -1 starboard, 0 = the natural turn
    const shownSide = r => r === 'port' || r === 'both-port' ? 1 : r === 'starboard' || r === 'both-starboard' ? -1 : 0;

    // rounding of a mark (auto if not set)
    function markSide(course, markIdx, auto) {
        const r = course.marks && course.marks[markIdx] && course.marks[markIdx].rounding;
        return ROUNDINGS.includes(r) ? r : auto;
    }

    // Rounding as shown to people
    const sideName = r => ({ port: 'left', starboard: 'right', both: 'both', 'both-port': 'both (shown left)',
                             'both-starboard': 'both (shown right)' }[r] || r);

    // Rewrite every order of a course with fn(seq) -> seq, keeping the names.
    // Returns false (order left alone) if the course has no valid order.
    function rewriteOrders(course, fn) {
        const os = orderList(course);
        if (!os) return false;
        course.order = formatOrders(os.map(o => ({ name: o.name, seq: fn(o.seq) })));
        return true;
    }

    // Keep the custom orders consistent after inserting a mark at 0-based index
    // insertIndex: renumber, and put the new mark between prevKey and nextKey (old
    // numbering) wherever an order sails that leg. fromFirst (prevKey 'S' only): true/false
    // = only the leg from the first S (the start line) / from a mid-race S (the start
    // mark, with start.roundMark), as those are different legs
    function insertMark(course, insertIndex, prevKey, nextKey, fromFirst) {
        const num = insertIndex + 1;
        const shift = k => typeof k === 'number' && k >= num ? k + 1 : k;
        const pk = shift(prevKey), nk = shift(nextKey);
        renumberPins(course, shift);
        rewriteOrders(course, ks => {
            const shifted = ks.map(shift), out = [];
            shifted.forEach((k, i) => {
                out.push(k);
                if (k === pk && shifted[i + 1] === nk && (typeof fromFirst !== 'boolean' || (i === 0) === fromFirst))
                    out.push(num);
            });
            return out;
        });
    }

    // Split the leg sailed into a mark (0-based index, or 'finish') with a new mark at
    // its middle. With a custom order this is the leg into the mark's first visit on the
    // order called `name` (default the first); the new mark goes into every occurrence of
    // that leg in every order. Returns false if nothing to split.
    function splitLeg(course, target, name) {
        const key = target === 'finish' ? 'F' : target + 1;
        if (key !== 'F' && !(course.marks && course.marks[target])) return false;
        let view = course;
        if (name) { view = Object.assign({}, course); routeOf.set(view, name); }
        const seq = sequence(view);
        const i = seq.findIndex(e => e.key === key);
        if (i < 1) return false;
        const a = seq[i - 1].pt, b = seq[i].pt;
        if (distanceKm(a, b) * 1000 < 1) return false;      // e.g. from a pin that is this mark
        let lon = (a.lon + unwrapLon(b.lon, a.lon)) / 2;
        lon = ((lon + 540) % 360) - 180;
        const insertIndex = key === 'F' ? (course.marks ? course.marks.length : 0) : target;
        if (!course.marks) course.marks = [];
        const fromFirst = seq[i - 1].key === 'S' && roundsStartMark(course) ? i === 1 : undefined;
        insertMark(course, insertIndex, seq[i - 1].key, key, fromFirst);
        course.marks.splice(insertIndex, 0, { lat: (a.lat + b.lat) / 2, lon });
        return true;
    }

    // Delete the 1-based mark num, keeping the custom orders and pin marks consistent.
    // Returns the lines ('start'/'finish') whose pin was this mark and couldn't stay exactly
    // where it was.
    function deleteMark(course, num) {
        const fix = renumberPins(course, k => k === num ? 0 : k > num ? k - 1 : k);
        const ok = rewriteOrders(course, ks => {
            const out = [];
            for (const k of ks) {
                if (k === num) continue;
                const k2 = typeof k === 'number' && k > num ? k - 1 : k;
                if (out.length && out[out.length - 1] === k2) continue;
                out.push(k2);
            }
            return out;
        });
        if (!ok) delete course.order;
        course.marks.splice(num - 1, 1);
        return fix();
    }

    // Delete the start ('start') or finish ('finish'): the first/last mark takes its place
    // (the orders go, as the marks renumber). Returns as deleteMark.
    function deleteEnd(course, which) {
        const marks = Array.isArray(course.marks) ? course.marks : [], n = marks.length;
        delete course.order;
        let fix = () => [];
        if (which === 'start') {
            if (n) { fix = renumberPins(course, k => k === 1 ? 0 : k - 1); course.start = marks.shift(); delete course.start.pin; }
            else { course.start = course.finish; course.finish = null; }
        } else {
            if (n) { fix = renumberPins(course, k => k === n ? 0 : k); course.finish = marks.pop(); delete course.finish.pin; }
            else course.finish = null;
        }
        return fix();
    }

    function legLengthText(a, b) {
        const km = distanceKm(a, b);
        return `${km < 1 ? Math.round(km * 1000) + ' m' : km.toFixed(2) + ' km'} / ${(km / 1.852).toFixed(2)} nm`;
    }

    // Draw the ordered route: legs offset to the rounding side, arcs around each mark
    // in the rounding direction, direction arrows, and optional leg labels
    function draw(map, course, opts, add, renderer) {
        const seq = sequence(course);
        if (seq.length < 2) return;
        // multi-course: B3, SB, FB (as on the icons)
        const keyName = k => typeof k === 'number' ? (opts.letter || '') + markLabel(course, k) : opts.letter ? k + opts.letter : k;
        const auto = autoSide(seq);
        const ref = opts.ref !== undefined ? opts.ref : seq[0].pt.lon;  // longitude the page draws around
        const P = seq.map(e => map.latLngToLayerPoint([e.pt.lat, unwrapLon(e.pt.lon, ref)]));
        const last = seq.length - 1;
        // turning points: every mark visit, and the start when the course crosses its line mid-race
        const isTurn = i => i > 0 && i < last && (seq[i].mark !== null || seq[i].key === 'S');
        // crossing the start line on the way to the finish (…S F) is sailed straight through:
        // no end is rounded, the route just turns naturally towards the finish
        const passThrough = i => seq[i].key === 'S' && i + 1 === last && seq[last].key === 'F' && !roundsStartMark(course);
        const roundingAt = i => passThrough(i) ? undefined
            : (seq[i].mark !== null ? course.marks[seq[i].mark] : course.start || {}).rounding;
        // turn at point i on screen (>0 = clockwise, i.e. to starboard)
        const turnAt = i => {
            const a = P[i].subtract(P[i - 1]), b = P[i + 1].subtract(P[i]);
            return Math.atan2(a.x * b.y - a.y * b.x, a.x * b.x + a.y * b.y);
        };
        // +1 = offset to the right of travel (mark passed to port), -1 = left.
        // 'both', and a mid-race start crossing with no rounding set, turn the natural way.
        // Crossing the start line mid-race with a pin: the sailor goes between the start
        // mark and the pin, then rounds one end. Left = round the end on the left (to port),
        // Right = the end on the right (to starboard); Both/auto take the natural turn.
        // The crossing is drawn as a rounding of that end; alt = the other end, for Both.
        const gate = {};
        const spl = roundsStartMark(course) ? null : pinLine(course, 'S');
        const lineEnds = spl ? [spl.mark, spl.pin].map(p => map.latLngToLayerPoint([p.lat, unwrapLon(p.lon, ref)])) : null;
        if (spl) {
            const ends = lineEnds;
            for (let i = 1; i < last; i++) {
                if (seq[i].key !== 'S' || passThrough(i)) continue;
                const din = P[i].subtract(P[i - 1]), len = Math.hypot(din.x, din.y);
                if (!(len > 0)) continue;
                const n = L.point(-din.y / len, din.x / len);  // right of travel
                const v = ends[1].subtract(P[i]);
                const right = v.x * n.x + v.y * n.y > 0 ? ends[1] : ends[0];
                const left = right === ends[1] ? ends[0] : ends[1];
                const side = shownSide(roundingAt(i)) || (turnAt(i) > 0 ? -1 : 1);
                gate[i] = { side, mid: P[i], end: side > 0 ? left : right, alt: side > 0 ? right : left };
                gate[i].R = gate[i].mid.distanceTo(gate[i].end);
                P[i] = gate[i].end;  // S is never adjacent to another S, so later turnAt() is unaffected
            }
        }
        const sideAt = i => {
            if (gate[i]) return gate[i].side;
            const r = roundingAt(i), s = shownSide(r);
            if (s) return s;
            if (isBoth(r) || seq[i].mark === null) return turnAt(i) > 0 ? -1 : 1;
            return auto === 'port' ? 1 : -1;
        };
        const sideSign = i => {
            if (isTurn(i)) return sideAt(i);
            const j = i === 0 ? 1 : i - 1;
            return j <= last && isTurn(j) ? sideAt(j) : auto === 'port' ? 1 : -1;
        };
        // offset of each leg's turning ends; a pair of points reused goes further out
        const pairUse = {}, legR = [];
        for (let i = 0; i + 1 < seq.length; i++) {
            const ka = `${seq[i].pt.lat},${seq[i].pt.lon}`, kb = `${seq[i + 1].pt.lat},${seq[i + 1].pt.lon}`;
            const pk = ka < kb ? ka + '|' + kb : kb + '|' + ka;
            const k = pairUse[pk] = (pairUse[pk] === undefined ? 0 : pairUse[pk] + 1);
            legR.push(OFFSET_PX + k * GAP_PX);
        }
        // signed offset (>0 = right of travel) of leg j's end at point i; start/finish
        // ends go to the point itself (the mark, or the middle of its pin line)
        // a pass-through start crossing turns close to the middle of its line, well inside it
        const passR = j => lineEnds ? Math.min(legR[j], 0.4 * lineEnds[0].distanceTo(lineEnds[1]) / 2) : legR[j];
        const offsetAt = (i, j) => !isTurn(i) ? 0 : sideSign(i) * (gate[i] ? gate[i].R : passThrough(i) ? passR(j) : legR[j]);
        // mark-to-mark turn at point i is away from its rounding side
        const away = i => sideSign(i) * turnAt(i) > 0;
        const angleBetween = (a, b) => Math.atan2(a.x * b.y - a.y * b.x, a.x * b.x + a.y * b.y);
        // common tangent from circle (c0, signed offset q0) to circle (c1, q1)
        const tangent = (c0, q0, c1, q1) => {
            const len = c0.distanceTo(c1);
            const u = len > 0 ? c1.subtract(c0).divideBy(len) : L.point(1, 0);
            const s = len > 0 ? (q1 - q0) / len : 0;
            const sn = Math.abs(s) < 1 ? s : 0, cs = Math.sqrt(1 - sn * sn);  // too close: no tangent
            const v = L.point(u.x * cs - u.y * sn, u.x * sn + u.y * cs);
            const n = L.point(-v.y, v.x);  // right of travel in screen coords
            return { v, n, from: c0.add(n.multiplyBy(q0)), to: c1.add(n.multiplyBy(q1)) };
        };
        // Each leg is tangent to the turn before and after it, so it carries on from
        // where the previous rounding ended. A mark passed while turning gently away
        // from it is left abeam, then the route curves round a point on the far side.
        const legs = [], centre = [], fillet = [];
        let c0 = P[0], q0 = 0;
        for (let i = 0; i + 1 < seq.length; i++) {
            const j = i + 1, q1 = offsetAt(j, i), sj = sideSign(j), g = gate[j];
            let t = tangent(c0, q0, P[j], q1), gc = null;
            if (g) {
                // start line crossed mid-race: through the middle of the line, then round
                // the chosen end on a circle (tangent to the leg) that keeps the end inside;
                // crossing very obliquely, round the end itself
                const tm = tangent(c0, q0, g.mid, 0), k = tm.n.multiplyBy(-sj), e = g.end.subtract(g.mid);
                const ke = k.x * e.x + k.y * e.y, m = 0.3 * g.R;
                if (ke - m > 0.05 * g.R) {
                    const rho = Math.max(ke, (g.R * g.R - m * m) / (2 * (ke - m)));
                    t = tm;
                    gc = { c: g.mid.add(k.multiplyBy(rho)), q: sj * rho };
                }
            }
            legs.push({ n: t.n, sa: sideSign(i), sb: sj, from: t.from, to: t.to });
            if (j === last) break;
            const w = tangent(t.to, 0, P[j + 1], offsetAt(j + 1, j)).v, tw = angleBetween(t.v, w);
            if (gc) {
                c0 = gc.c;
                q0 = gc.q;
            } else if (!g && !isBoth(roundingAt(j)) && away(j) && Math.abs(turnAt(j)) < Math.PI / 2 && sj * tw > 0) {
                fillet[j] = true;
                c0 = t.to.add(t.n.multiplyBy(sj * FILLET_PX));
                q0 = -sj * FILLET_PX;
            } else {
                // leave at the offset arrived on, moving out to this leg's own offset
                // only as far as the size of the turn leaves room for
                const ease = Math.min(1, (tw / (Math.PI / 2)) ** 2);
                c0 = P[j];
                q0 = q1 + (offsetAt(j, j) - q1) * ease;
            }
            centre[j] = c0;
        }

        const route = [legs[0].from, legs[0].to];
        const dashed = [];  // [from, to] index ranges of route drawn dashed
        const forks = [];   // either-way alternatives: {c, a0, r, dir, sweep, [R]}
        for (let i = 1; i < legs.length; i++) {
            const c = centre[i], pin = legs[i - 1].to, pout = legs[i].from;
            const rin = pin.distanceTo(c), rout = pout.distanceTo(c);
            const a0 = Math.atan2(pin.y - c.y, pin.x - c.x);
            let d = Math.atan2(pout.y - c.y, pout.x - c.x) - a0;
            while (d > Math.PI) d -= 2 * Math.PI;
            while (d <= -Math.PI) d += 2 * Math.PI;
            let theta = 0;
            if (!fillet[i]) {
                // round in the rounding direction (port: anticlockwise on screen); only a
                // turn away from the rounding side loops right round the mark
                const dn = d;
                if (sideSign(i) > 0) { while (d > 0) d -= 2 * Math.PI; }
                else { while (d < 0) d += 2 * Math.PI; }
                if (!away(i) && Math.abs(d) > 1.5 * Math.PI) d = dn;
                // either way round a start line: from the middle of the line, both ways round
                // dashed for the same angle; the way drawn then carries on solid
                if (isBoth(roundingAt(i))) {
                    if (gate[i]) {
                        const g = gate[i];
                        theta = Math.min(Math.abs(d), Math.PI);
                        forks.push({ c: g.alt, a0: Math.atan2(g.mid.y - g.alt.y, g.mid.x - g.alt.x), r: g.mid.distanceTo(g.alt),
                                     R: g.mid.distanceTo(g.alt), dir: -Math.sign(d || 1), sweep: theta });
                    } else {
                        forks.push({ c, a0, r: rin, dir: -Math.sign(d || 1),
                                     sweep: Math.min(4.7, Math.max(2.6, (2 * Math.PI - Math.abs(d)) * 0.6)) });
                    }
                }
            }
            // segments of at most 0.2 rad, but no shorter than ~3 px
            const arcLen = Math.abs(d) * Math.max(rin, rout) + Math.abs(rout - rin);
            const steps = Math.max(1, Math.min(Math.floor(arcLen / 3),
                                               Math.max(Math.ceil(Math.abs(d) / 0.2), Math.ceil(Math.abs(rout - rin) / 2))));
            const fs = [];
            for (let j = 1; j < steps; j++) fs.push(j / steps);
            if (theta > 0 && theta < Math.abs(d)) fs.push(theta / Math.abs(d));
            fs.sort((x, y) => x - y);
            const dashFrom = route.length - 1;
            let dashTo = dashFrom;
            for (const f of fs) {
                // radius eased between the two legs' offsets so the ends stay tangent
                const ang = a0 + d * f, rr = rin + (rout - rin) * f * f * (3 - 2 * f);
                route.push(L.point(c.x + rr * Math.cos(ang), c.y + rr * Math.sin(ang)));
                if (theta > 0 && Math.abs(d) * f <= theta + 1e-9) dashTo = route.length - 1;
            }
            if (arcLen >= 1.5 || dashTo > dashFrom) route.push(pout);
            if (theta > 0 && theta >= Math.abs(d) - 1e-9) dashTo = route.length - 1;
            if (dashTo > dashFrom) dashed.push([dashFrom, dashTo]);
            route.push(legs[i].to);
        }
        const lineStyle = { color: opts.color || '#ff6600', weight: 3, opacity: opts.opacity || 0.85, interactive: false,
                            routePiece: true, renderer };  // marks the route's own pieces (vs. alternative arcs)
        let at = 0;
        const piece = (a, b, extra) => {
            if (b > a) add(L.polyline(route.slice(a, b + 1).map(p => map.layerPointToLatLng(p)), { ...lineStyle, ...extra }));
        };
        for (const [a, b] of dashed) {
            piece(at, a);
            piece(a, b, { weight: 4, dashArray: '9, 7' });
            at = b;
        }
        piece(at, route.length - 1);

        // either-direction roundings: a dashed part-arc the other way round, with an arrowhead
        // drawn a little outside the route's offset so it stands clear of it
        forks.forEach(f => {
            const alt = f.dir * f.sweep, R = f.R !== undefined ? f.R : f.r + 18;
            const steps = Math.max(2, Math.ceil(Math.abs(alt) / 0.12));
            const pts = [];
            for (let j = 0; j <= steps; j++) {
                const ang = f.a0 + alt * j / steps, rr = f.r + (R - f.r) * Math.min(1, 3 * j / steps);
                pts.push(map.layerPointToLatLng(L.point(f.c.x + rr * Math.cos(ang), f.c.y + rr * Math.sin(ang))));
            }
            add(L.polyline(pts, { color: opts.color || '#ff6600', weight: 4, opacity: opts.opacity || 0.9,
                                  dashArray: '9, 7', interactive: false, renderer }));
            const end = f.a0 + alt, sg = Math.sign(alt);
            const deg = Math.atan2(Math.cos(end) * sg, -Math.sin(end) * sg) * 180 / Math.PI;
            add(L.marker(pts[pts.length - 1], {
                icon: L.divIcon({
                    className: 'leg-arrow', iconSize: [24, 24], iconAnchor: [12, 12],
                    html: `<svg width="24" height="24" viewBox="-9 -9 18 18" style="transform:rotate(${deg}deg)">` +
                          `<path d="M-6,-6 L7,0 L-6,6 L-2,0 Z" fill="${opts.color || '#ff6600'}" stroke="#7c2d12" stroke-width="1"/></svg>`
                }),
                interactive: false, keyboard: false
            }));
        });

        const arrows = [];
        legs.forEach(g => {
            const mid = g.from.add(g.to).divideBy(2);
            const deg = Math.atan2(g.to.y - g.from.y, g.to.x - g.from.x) * 180 / Math.PI;
            arrows.push(mid);
            add(L.marker(map.layerPointToLatLng(mid), {
                icon: L.divIcon({
                    className: 'leg-arrow', iconSize: [18, 18], iconAnchor: [9, 9],
                    html: `<svg width="18" height="18" viewBox="-9 -9 18 18" style="transform:rotate(${deg}deg)">` +
                          `<path d="M-6,-6 L7,0 L-6,6 L-2,0 Z" fill="${opts.color || '#ff6600'}" stroke="#7c2d12" stroke-width="1"/></svg>`
                }),
                interactive: false, keyboard: false
            }));
        });
        if (!opts.labels) return;
        const decl = declinationAt(seq.map(e => e.pt));
        const items = legs.map((g, i) => ({
            a: g.from, b: g.to, n: g.n, pref: (g.sa + g.sb) >= 0 ? 1 : -1,
            html: legLabelHtml(seq[i].pt, seq[i + 1].pt, decl, `${keyName(seq[i].key)}→${keyName(seq[i + 1].key)}: `)
        }));
        // the route's points, arrows, and the start/finish mark icons and pin ends
        // (with a pin, the route point is the middle of the line, not the mark)
        const lp = p => map.latLngToLayerPoint([p.lat, unwrapLon(p.lon, ref)]);
        const ends = [];
        for (const w of ['S', 'F']) {
            const pt = w === 'S' ? course.start : finishPoint(course), pl = pinLine(course, w);
            if (pt && !(w === 'F' && finishAtStart(course))) ends.push(box(lp(pt), 30, 30));
            if (pl) ends.push(box(lp(pl.pin), 16, 16));
        }
        // every mark icon, including marks this order doesn't visit
        (course.marks || []).forEach(m => ends.push(box(lp(m), 30, 30)));
        const obstacles = P.map(p => box(p, 30, 30)).concat(arrows.map(p => box(p, 18, 18)), ends);
        const shown = items.filter(it => it.html);
        placeLabels(map, shown, obstacles).forEach((c, i) => add(labelMarker(map, c, shown[i].html)));
    }

    // --- buttons to choose between named orders ---
    let orderCss = false;
    function addOrderCss() {
        if (orderCss) return;
        orderCss = true;
        const st = document.createElement('style');
        st.textContent = `
.order-picker { display: flex; flex-wrap: wrap; gap: 4px; justify-content: flex-end; max-height: 40vh; overflow-y: auto; overscroll-behavior: contain; }
.order-picker button { background: rgba(26, 26, 46, 0.9); color: #e0e0e0; border: 1px solid #555; border-radius: 6px;
    padding: 0 12px; min-height: 32px; font: 600 13px/1 inherit; font-family: inherit; cursor: pointer; white-space: nowrap;
    max-width: 100%; overflow: hidden; text-overflow: ellipsis; }
.order-picker button:hover { border-color: #aaa; }
.order-picker button.active { background: #f97316; border-color: #f97316; color: #fff; }
@media (pointer: coarse) { .order-picker button { min-height: 40px; padding: 0 14px; } }`;
        document.head.appendChild(st);
    }

    // Fill el with a button per named order of the course file (hidden if there's no choice).
    // chosen: the page's chosen name (null = first); onPick(name) on a click.
    // Returns the name shown as active, or null.
    function orderButtons(el, course, chosen, onPick) {
        addOrderCss();
        const names = orderNames(course);
        el.classList.add('order-picker');
        el.style.display = names.length ? '' : 'none';
        el._orderPick = onPick;
        const active = names.length ? resolveOrder(course, chosen) : null;
        // same buttons as already shown: keep them (and keyboard focus)
        const key = JSON.stringify([names, active]);
        if (el._orderKey === key && el.childElementCount === names.length) return active;
        el._orderKey = key;
        el.textContent = '';
        if (!names.length) return null;
        for (const n of names) {
            const b = document.createElement('button');
            b.type = 'button';
            b.textContent = n;
            b.title = `Show the ${n} course`;
            if (n === active) { b.classList.add('active'); b.setAttribute('aria-pressed', 'true'); }
            b.addEventListener('click', e => { e.stopPropagation(); el._orderPick(n); });
            el.appendChild(b);
        }
        return active;
    }

    // --- leg labels with overlap avoidance (screen space, so redrawn on zoom) ---

    const fmt3 = v => String(Math.round(v) % 360).padStart(3, '0');

    function declinationAt(pts) {
        if (typeof wmmDeclination !== 'function' || !pts.length) return null;
        const ref = pts[0].lon;
        return wmmDeclination(pts.reduce((a, p) => a + p.lat, 0) / pts.length,
                              pts.reduce((a, p) => a + unwrapLon(p.lon, ref), 0) / pts.length);
    }

    // what leg labels show; both off = no labels
    const labelOpts = { bearing: true, distance: true };

    function legLabelHtml(a, b, decl, prefix = '') {
        const lines = [];
        if (labelOpts.bearing) {
            const t = bearingDeg(a, b);
            lines.push(decl === null ? `${fmt3(t)}°T` : `${fmt3(t)}°T / ${fmt3((t - decl + 360) % 360)}°M`);
        }
        if (labelOpts.distance) lines.push(legLengthText(a, b));
        if (!lines.length) return null;
        lines[0] = prefix + lines[0];
        return `<div>${lines.join('<br>')}</div>`;
    }

    const box = (c, w, h) => ({ x0: c.x - w / 2, y0: c.y - h / 2, x1: c.x + w / 2, y1: c.y + h / 2 });
    const overlapArea = (p, q) => Math.max(0, Math.min(p.x1, q.x1) - Math.max(p.x0, q.x0)) *
                                  Math.max(0, Math.min(p.y1, q.y1) - Math.max(p.y0, q.y0));

    // rendered size of a label, measured once per distinct text
    const sizeCache = new Map();
    function labelSize(map, html) {
        if (sizeCache.has(html)) return sizeCache.get(html);
        const host = document.createElement('div');
        host.className = 'leg-label';
        host.style.cssText = 'position:absolute;left:-9999px;top:0;visibility:hidden';
        host.innerHTML = html;
        map.getContainer().appendChild(host);
        const el = host.firstElementChild;
        const sz = { w: el.offsetWidth || 120, h: el.offsetHeight || 36 };
        host.remove();
        sizeCache.set(html, sz);
        return sz;
    }

    // Boxes bucketed on a coarse screen grid so overlap tests only look nearby
    function boxGrid(cell = 80) {
        const cells = new Map();
        const each = (b, fn) => {
            for (let gx = Math.floor(b.x0 / cell); gx <= Math.floor(b.x1 / cell); gx++)
                for (let gy = Math.floor(b.y0 / cell); gy <= Math.floor(b.y1 / cell); gy++) fn(gx + ',' + gy);
        };
        return {
            add(b) { each(b, k => { const a = cells.get(k); if (a) a.push(b); else cells.set(k, [b]); }); },
            cost(r) {
                const seen = new Set();
                let c = 0;
                each(r, k => (cells.get(k) || []).forEach(q => { if (!seen.has(q)) { seen.add(q); c += overlapArea(r, q); } }));
                return c;
            }
        };
    }

    // Greedy placement: each label (shorter legs first) takes the first candidate
    // spot beside its leg that clears placed labels and obstacles; candidates slide
    // along the leg, then try the other side, then further out. Returns centres.
    function placeLabels(map, items, obstacles) {
        const PAD = 3;
        const placed = boxGrid();
        obstacles.forEach(b => placed.add(b));
        const out = new Array(items.length);
        const order = items.map((it, i) => i).sort((i, j) =>
            items[i].a.distanceTo(items[i].b) - items[j].a.distanceTo(items[j].b));
        const ts = [0.5, 0.4, 0.6, 0.3, 0.7, 0.2, 0.8];
        for (const i of order) {
            const it = items[i];
            const { w, h } = labelSize(map, it.html);
            const clear = 8 + Math.abs(it.n.x) * w / 2 + Math.abs(it.n.y) * h / 2;
            const step = Math.abs(it.n.x) * w + Math.abs(it.n.y) * h + 4;
            let best = null, bestCost = Infinity;
            search:
            for (const extra of [0, 1, 2]) {
                for (const side of [it.pref, -it.pref]) {
                    for (const t of ts) {
                        const c = it.a.add(it.b.subtract(it.a).multiplyBy(t))
                                      .add(it.n.multiplyBy(side * (clear + extra * step)));
                        const cost = placed.cost(box(c, w + 2 * PAD, h + 2 * PAD));
                        if (cost === 0) { best = c; break search; }
                        if (cost < bestCost) { bestCost = cost; best = c; }
                    }
                }
            }
            out[i] = best;
            placed.add(box(best, w, h));
        }
        return out;
    }

    function labelMarker(map, c, html) {
        return L.marker(map.layerPointToLatLng(c), {
            icon: L.divIcon({ className: 'leg-label', iconSize: [0, 0], html }),
            interactive: false, keyboard: false
        });
    }

    // Labels for straight legs between consecutive points (plain courses, drawing)
    function drawLegLabels(map, pts, opts, add) {
        if (pts.length < 2) return;
        const ref = opts.ref !== undefined ? opts.ref : pts[0].lon;
        const P = pts.map(p => map.latLngToLayerPoint([p.lat, unwrapLon(p.lon, ref)]));
        const decl = declinationAt(pts);
        const items = [];
        for (let i = 0; i + 1 < pts.length; i++) {
            const len = P[i].distanceTo(P[i + 1]);
            const u = len > 0 ? P[i + 1].subtract(P[i]).divideBy(len) : L.point(1, 0);
            items.push({ a: P[i], b: P[i + 1], n: L.point(-u.y, u.x), pref: 1,
                         html: legLabelHtml(pts[i], pts[i + 1], decl) });
        }
        const shown = items.filter(it => it.html);
        // opts.avoid: other icons ({lat, lon}) the labels should keep clear of
        const avoid = (opts.avoid || []).map(p => box(map.latLngToLayerPoint([p.lat, unwrapLon(p.lon, ref)]), 30, 30));
        placeLabels(map, shown, P.map(p => box(p, 30, 30)).concat(avoid)).forEach((c, i) => add(labelMarker(map, c, shown[i].html)));
    }

    // --- checking a course read from a file; throws with the reason ---

    const isNum = v => typeof v === 'number' && Number.isFinite(v);
    const isObj = v => v !== null && typeof v === 'object' && !Array.isArray(v);

    // Check an imported start/finish ('S'/'F') or mark; throws with the reason
    function checkImportedPoint(p, what, kind) {
        if (!isObj(p) || !isNum(p.lat) || !isNum(p.lon) || Math.abs(p.lat) > 90 || Math.abs(p.lon) > 180)
            throw new Error(`missing or invalid ${what} position`);
        if (p.comment !== undefined && typeof p.comment !== 'string') throw new Error(`invalid ${what} comment`);
        if ((kind === 'mark' || kind === 'S') && p.rounding !== undefined && !ROUNDINGS.includes(p.rounding))
            throw new Error(`invalid ${what} rounding`);
        if (kind === 'S' && p.roundMark !== undefined && typeof p.roundMark !== 'boolean' && p.roundMark !== 'pin')
            throw new Error(`invalid ${what} round mark`);
        if (kind === 'F' && p.atStart !== undefined && typeof p.atStart !== 'boolean')
            throw new Error(`invalid ${what} at start`);
        if (kind === 'mark' && p.label !== undefined && !validLabel(p.label)) throw new Error(`invalid ${what} label`);
        if ((kind === 'mark' || kind === 'F') && p.color !== undefined && p.color !== safeColor(p.color, null))
            throw new Error(`invalid ${what} colour`);
        if (kind === 'mark') {
            // marks have no pin
        } else if (p.pin !== undefined && (!isObj(p.pin) ||
                                           (p.pin.mark !== undefined && !(Number.isInteger(p.pin.mark) && p.pin.mark >= 1)) ||
                                           (p.pin.mark === undefined || p.pin.dist !== undefined) &&
                                           (!isNum(p.pin.dist) || !(p.pin.dist > 0 && p.pin.dist <= MAX_PIN_M)) ||
                                           (p.pin.mark === undefined || p.pin.side !== undefined) &&
                                           (p.pin.side !== 'left' && p.pin.side !== 'right') ||
                                           (p.pin.skew !== undefined && !(isNum(p.pin.skew) && Math.abs(p.pin.skew) <= 90)) ||
                                           (p.pin.color !== undefined && p.pin.color !== safeColor(p.pin.color, null)))) {
            throw new Error(`invalid ${what} pin`);
        }
    }

    // Check one course (A, or one of extraCourses) of a course file
    function checkImportedSub(j, prefix) {
        if (!isObj(j)) throw new Error(`${prefix}not a course`);
        checkImportedPoint(j.start, prefix + 'start', 'S');
        checkImportedPoint(j.finish, prefix + 'finish', 'F');
        if (j.marks !== undefined) {
            if (!Array.isArray(j.marks)) throw new Error(`invalid ${prefix}marks`);
            j.marks.forEach((m, i) => checkImportedPoint(m, `${prefix}mark ${i + 1}`, 'mark'));
            const names = rawNames(j.marks).map(n => n.toUpperCase());
            if (new Set(names).size !== names.length) throw new Error(`${prefix}marks share a name`);
        }
        const nm = Array.isArray(j.marks) ? j.marks.length : 0;
        for (const [w, p] of [['start', j.start], ['finish', j.finish]])
            if (p.pin && p.pin.mark !== undefined) {
                if (p.pin.mark > nm) throw new Error(`${prefix}${w} pin is a mark that doesn't exist`);
            }
        if (j.order !== undefined && typeof j.order !== 'string') throw new Error(`invalid ${prefix}order`);
    }

    function checkCourse(j) {
        checkImportedSub(j, '');
        if (j.info !== undefined && (typeof j.info !== 'string' || j.info.length > MAX_INFO))
            throw new Error('invalid race information');
        if (j.extraCourses !== undefined) {
            if (!Array.isArray(j.extraCourses) || j.extraCourses.length > MAX_COURSES - 1)
                throw new Error('invalid extra courses');
            j.extraCourses.forEach((x, i) => checkImportedSub(x, `course ${letterOf(i + 1)} `));
        }
    }

    // Show a stored colour in a colour <select>. A valid colour that isn't one of its
    // choices (e.g. from an import) gets a "Custom" choice, so saving the dialog keeps it.
    function setColorChoice(select, value) {
        select.querySelectorAll('option[data-custom]').forEach(o => o.remove());
        const v = safeColor(value, null);
        if (!v) { select.value = ''; return; }
        let opt = [...select.options].find(o => o.value.toLowerCase() === v.toLowerCase());
        if (!opt) {
            opt = document.createElement('option');
            opt.value = v;
            opt.textContent = `Custom (${v})`;
            opt.dataset.custom = '1';
            select.appendChild(opt);
        }
        select.value = opt.value;
    }

    // --- course marker icons (Leaflet divIcons) ---

    function darkenColor(hex) {
        const r = parseInt(hex.slice(1, 3), 16);
        const g = parseInt(hex.slice(3, 5), 16);
        const b = parseInt(hex.slice(5, 7), 16);
        const darken = (v) => Math.max(0, Math.floor(v * 0.7)).toString(16).padStart(2, '0');
        return `#${darken(r)}${darken(g)}${darken(b)}`;
    }

    // letter: course letter shown on the icon when the file has several courses
    function startIcon(label, letter) {
        const text = letter ? `S<tspan font-size="9" dy="1">${letter}</tspan>` : 'S';
        const svg = `
            <svg width="32" height="32" viewBox="-16 -16 32 32" xmlns="http://www.w3.org/2000/svg">
                <circle cx="0" cy="0" r="12" fill="#22c55e" stroke="#166534" stroke-width="2"/>
                <text x="0" y="5" text-anchor="middle" fill="white" font-size="12" font-weight="bold">${text}</text>
            </svg>
        `;
        const labelHtml = label ? `<div class="marker-label">${label}</div>` : '';
        return L.divIcon({
            html: `<div style="position:relative">${svg}${labelHtml}</div>`,
            className: 'course-marker',
            iconSize: [32, 32 + (label ? 20 : 0)],
            iconAnchor: [16, 16]
        });
    }

    function markIcon(number, color, label) {
        color = color || markColor;
        const strokeColor = darkenColor(color);
        const len = String(number).length;
        const fs = len > 4 ? 6.5 : len > 3 ? 7.5 : len > 2 ? 9 : 11;
        // white number unless it's hard to read on this fill (WCAG contrast < 2.5:1, e.g.
        // yellow or bright green) and dark text reads better
        const lin = i => { const c = parseInt(color.slice(i, i + 2), 16) / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
        const lum = 0.2126 * lin(1) + 0.7152 * lin(3) + 0.0722 * lin(5);
        const white = 1.05 / (lum + 0.05), dark = (lum + 0.05) / (0.0215 + 0.05);  // vs #1f2937
        const textColor = white < 2.5 && dark > white ? '#1f2937' : 'white';
        const svg = `
            <svg width="32" height="32" viewBox="-16 -16 32 32" xmlns="http://www.w3.org/2000/svg">
                <circle cx="0" cy="0" r="12" fill="${color}" stroke="${strokeColor}" stroke-width="2"/>
                <text x="0" y="${fs === 11 ? 5 : 4}" text-anchor="middle" fill="${textColor}" font-size="${fs}" font-weight="bold">${number}</text>
            </svg>
        `;
        const labelHtml = label ? `<div class="marker-label">${label}</div>` : '';
        return L.divIcon({
            html: `<div style="position:relative">${svg}${labelHtml}</div>`,
            className: 'course-marker',
            iconSize: [32, 32 + (label ? 20 : 0)],
            iconAnchor: [16, 16]
        });
    }

    // fill: optional finish.color; with one the finish is a circle marked F in that
    // colour (FB etc. with several courses), otherwise the chequered flag
    function finishIcon(label, letter, color, fill) {
        if (safeColor(fill, null)) return markIcon(letter ? `F${letter}` : 'F', fill, label);
        const badge = letter ? `<circle cx="10" cy="-10" r="6" fill="${color}" stroke="white" stroke-width="1"/>` +
                               `<text x="10" y="-7" text-anchor="middle" fill="white" font-size="9" font-weight="bold">${letter}</text>` : '';
        const svg = `
            <svg width="32" height="32" viewBox="-16 -16 32 32" xmlns="http://www.w3.org/2000/svg">
                <rect x="-12" y="-12" width="24" height="24" fill="white" stroke="#333" stroke-width="2" rx="3"/>
                <rect x="-12" y="-12" width="6" height="6" fill="#333"/>
                <rect x="0" y="-12" width="6" height="6" fill="#333"/>
                <rect x="-6" y="-6" width="6" height="6" fill="#333"/>
                <rect x="6" y="-6" width="6" height="6" fill="#333"/>
                <rect x="-12" y="0" width="6" height="6" fill="#333"/>
                <rect x="0" y="0" width="6" height="6" fill="#333"/>
                <rect x="-6" y="6" width="6" height="6" fill="#333"/>
                <rect x="6" y="6" width="6" height="6" fill="#333"/>
                ${badge}
            </svg>
        `;
        const labelHtml = label ? `<div class="marker-label">${label}</div>` : '';
        return L.divIcon({
            html: `<div style="position:relative">${svg}${labelHtml}</div>`,
            className: 'course-marker',
            iconSize: [32, 32 + (label ? 20 : 0)],
            iconAnchor: [16, 16]
        });
    }

    // Layer that redraws itself on zoom (offsets and label placement are in pixels).
    // Built on first use so pages without Leaflet can still use the helpers.
    let ZoomLayer = null;
    // Its lines go in an SVG of their own: Chrome sometimes leaves part of it unpainted after a
    // zoom (the lines are all there; hiding and showing the SVG paints them), so it is
    // repainted once a zoom or resize has settled. Other lines on the map aren't touched.
    const makeZoomLayer = () => L.LayerGroup.extend({
        initialize(drawFn) {
            L.LayerGroup.prototype.initialize.call(this);
            this._drawFn = drawFn;
            this._svg = L.svg({ padding: 0.1, pane: 'courseRoutes' });
            this._frame = this._timer = null;
        },
        onAdd(map) {
            // routes go under the map's other lines (tracks, edit previews), above the tiles
            if (!map.getPane('courseRoutes')) {
                const pane = map.createPane('courseRoutes');
                pane.style.zIndex = 390;            // overlayPane is 400
                pane.style.pointerEvents = 'none';
            }
            L.LayerGroup.prototype.onAdd.call(this, map);
            map.on('zoomend', this._redraw, this);
            map.on('resize', this._repaintSoon, this);
            this._redraw();
        },
        onRemove(map) {
            map.off('zoomend', this._redraw, this);
            map.off('resize', this._repaintSoon, this);
            this._cancelRepaint();
            L.LayerGroup.prototype.onRemove.call(this, map);
            if (map.hasLayer(this._svg)) map.removeLayer(this._svg);
        },
        _redraw() {
            if (!this._map) return;
            this.clearLayers();
            this._drawFn(this._map, l => this.addLayer(l), this._svg);
            this._repaintSoon();
        },
        _cancelRepaint() {
            cancelAnimationFrame(this._frame);
            clearTimeout(this._timer);
            this._frame = this._timer = null;
        },
        // the frame after next, and again a little later
        _repaintSoon() {
            this._cancelRepaint();
            this._frame = requestAnimationFrame(() => { this._frame = requestAnimationFrame(() => this._repaint()); });
            this._timer = setTimeout(() => this._repaint(), 400);
        },
        _repaint() {
            const el = this._map && this._svg._container;
            if (!el || !el.isConnected) return;
            const was = el.style.display;
            el.style.display = 'none';
            el.getBoundingClientRect();     // forces the change through before showing it again
            el.style.display = was;
        }
    });

    const zoomLayer = fn => new (ZoomLayer || (ZoomLayer = makeZoomLayer()))(fn);

    return {
        parse, format, keys, parseOrders, formatOrders, orderList, orderNames, resolveOrder, forRoute, routeName, orderButtons, sequence, lengthKm, incomingLegs, incomingLegsHtml, autoSide, markSide, sideName, isBoth, insertMark, deleteMark,
        pinLine, pinLayers, pinText, movePinTo, pinMarkNum, hasPin, deleteEnd, pinClash, setMarkColor, defaultColorText, watchEventColor, startRounds, finishAtStart, finishPoint, syncFinish, splitLeg, escHtml, commentHtml, safeColor, distanceKm, bearingDeg,
        darkenColor, startIcon, markIcon, finishIcon, checkCourse, setColorChoice, MAX_INFO,
        MAX_COURSES, COURSE_COLORS, letterOf, subCourses, subCourse, courseCount, hasContent, plainCourse, removeCourse, markName, markLabel, markNames, labelError, LABEL_MAX,
        setLabelOptions: o => Object.assign(labelOpts, o),
        labelOptions: () => ({ ...labelOpts }),
        routeLayer: (course, opts = {}) => zoomLayer((m, add, renderer) => draw(m, course, opts, add, renderer)),
        legLabelLayer: (pts, opts = {}) => zoomLayer((m, add) => drawLegLabels(m, pts, opts, add))
    };
})();
