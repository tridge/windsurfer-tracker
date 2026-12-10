// Helpers shared by the sign-on pages (signon.html, signon-admin.html, home.html).
const SignonUtil = (() => {
    // element builder: h('div', {class: 'x', onclick: f}, 'text', child, ...); text is never parsed as HTML
    function h(tag, attrs, ...kids) {
        const el = document.createElement(tag);
        for (const [k, v] of Object.entries(attrs || {})) {
            if (v === null || v === undefined || v === false) continue;
            if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
            else if (k === 'class') el.className = v;
            else if (k === 'value') el.value = v;
            else el.setAttribute(k, v === true ? '' : v);
        }
        for (const c of kids.flat(Infinity)) {
            if (c === null || c === undefined || c === false) continue;
            el.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
        }
        return el;
    }

    // lower case, accents dropped, spaces collapsed
    function fold(s) {
        return (s || '').normalize('NFKD').replace(/[̀-ͯ]/g, '').toLowerCase().replace(/\s+/g, ' ').trim();
    }
    const foldSail = s => fold(s).toUpperCase().replace(/[^0-9A-Z]/g, '');

    // does a sailor match the search text: every word starts a word of the name, or the sail number contains it
    function matches(sailor, q) {
        const fq = fold(q);
        if (!fq) return false;
        const words = fold(sailor.name).split(/[\s\-']+/);
        if (fq.split(' ').every(w => words.some(n => n.startsWith(w)))) return true;
        const sq = foldSail(q);
        return sq.length > 0 && [sailor.sail_number, ...(sailor.sails || [])].some(x => foldSail(x).includes(sq));
    }

    // a sailor's sail numbers, latest used first, then their list's, one of each
    function sailOptions(sailor) {
        const out = [];
        for (const x of [...(sailor.sails || []), sailor.sail_number]) {
            if (x && !out.some(y => foldSail(y) === foldSail(x))) out.push(x);
        }
        return out;
    }

    function fmtTime(ts, tz) {
        if (!ts) return '';
        try {
            return new Intl.DateTimeFormat(undefined, { timeZone: tz, hour: '2-digit', minute: '2-digit' })
                .format(new Date(ts * 1000));
        } catch (e) {
            return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        }
    }

    // a day as "10th Dec 2026" (never the ambiguous 12/10/2026): from 'YYYY-MM-DD' or a unix time
    const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    function fmtDay(d) {
        let y, m, dd;
        if (typeof d === 'string') {
            const x = /^(\d{4})-(\d{2})-(\d{2})/.exec(d);
            if (!x) return d;
            [y, m, dd] = [+x[1], +x[2], +x[3]];
        } else if (d) {
            const t = new Date(d * 1000);
            [y, m, dd] = [t.getFullYear(), t.getMonth() + 1, t.getDate()];
        } else return '';
        const sfx = (dd % 10 === 1 && dd !== 11) ? 'st' : (dd % 10 === 2 && dd !== 12) ? 'nd' : (dd % 10 === 3 && dd !== 13) ? 'rd' : 'th';
        return `${dd}${sfx} ${MONTHS[m - 1]} ${y}`;
    }

    function todayIn(tz) {
        try {
            return new Intl.DateTimeFormat('en-CA', { timeZone: tz }).format(new Date());
        } catch (e) {
            return new Date().toISOString().slice(0, 10);
        }
    }

    // the time now in tz as HH:MM (24 hour)
    function nowHHMMIn(tz) {
        try {
            return new Intl.DateTimeFormat('en-GB', { timeZone: tz, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
                .format(new Date());
        } catch (e) {
            return new Date().toTimeString().slice(0, 5);
        }
    }

    // the day after a YYYY-MM-DD date
    function nextDay(ymd) {
        const d = new Date(ymd + 'T12:00:00Z');
        d.setUTCDate(d.getUTCDate() + 1);
        return d.toISOString().slice(0, 10);
    }

    function randomId(n = 16) {
        const a = new Uint8Array(n);
        crypto.getRandomValues(a);
        return Array.from(a, b => b.toString(16).padStart(2, '0')).join('');
    }

    // fetch JSON with a timeout; resolves {ok, status, data}, or rejects on a network failure
    async function api(url, { method = 'GET', headers = {}, body, timeout = 15000 } = {}) {
        const ctl = new AbortController();
        const t = setTimeout(() => ctl.abort(), timeout);
        try {
            const opts = { method, headers: { ...headers }, signal: ctl.signal, cache: 'no-store' };
            if (body !== undefined) {
                opts.headers['Content-Type'] = 'application/json';
                opts.body = JSON.stringify(body);
            }
            const r = await fetch(url, opts);
            let data = {};
            try { data = await r.json(); } catch (e) { /* not JSON */ }
            return { ok: r.ok, status: r.status, data };
        } finally {
            clearTimeout(t);
        }
    }

    const STATE_LABEL = { none: 'Not signed on', on: 'Signed on', off: 'Signed off',
                          ashore: 'Ashore (staff)', withdrawn: 'Withdrawn' };

    return { h, fold, foldSail, matches, sailOptions, fmtTime, fmtDay, todayIn, nowHHMMIn, nextDay, randomId, api, STATE_LABEL };
})();
