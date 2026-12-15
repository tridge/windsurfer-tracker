// Which event a page is for, and links to the event's other pages.
// The event is ?eid=N, else an event URL slug as the first part of the path
// (/toronto/event.html, which the web server serves as /event.html), from
// window.EVENT_SLUGS (slugs.js, written by the tracker server).
// Links within an event use its slug when it has one (toronto/review.html, or
// review.html from a page already under /toronto/), else ?eid=N.
const EventId = (() => {
    const slugs = (window.EVENT_SLUGS && typeof window.EVENT_SLUGS === 'object') ? window.EVENT_SLUGS : {};
    const has = s => Object.prototype.hasOwnProperty.call(slugs, s);
    const q = new URLSearchParams(location.search);
    // /<slug>/<page>: a page under an event's slug path
    const m = location.pathname.match(/^(.*\/)([a-z][a-z0-9-]*)\/([^/]*)$/);
    let pathSlug = m && has(m[2]) ? m[2] : null;
    const qEid = parseInt(q.get('eid'), 10) || null;
    const slugOf = id => Object.keys(slugs).find(s => slugs[s] === id) || null;
    let eid = qEid || (pathSlug ? slugs[pathSlug] : null);
    let slug = eid ? slugOf(eid) : null;
    // at /<name>/ (top level, served over http) that isn't an event's slug: the web server
    // only maps known slugs, so slugs.js is out of date or the address is wrong; stop,
    // rather than show another event (a file: URL or a site in a directory isn't checked)
    if (m && m[1] === '/' && !pathSlug && !qEid && /^https?:$/.test(location.protocol)) {
        document.write('<div style="font:16px sans-serif;padding:24px">No event at this address. ' +
                       '<a href="../index.html">All events</a></div>');
        window.stop();
    }
    // from here to the directory the pages are in
    let toRoot = pathSlug ? '../' : '';

    // URL of another page of this event: page with params (URLSearchParams, object or string)
    function href(page, params) {
        const p = new URLSearchParams(params || '');
        p.delete('eid');
        if (slug) {
            const qs = p.toString();
            return `${pathSlug === slug ? '' : toRoot + slug + '/'}${page}${qs ? '?' + qs : ''}`;
        }
        const all = new URLSearchParams();
        if (eid) all.set('eid', eid);
        p.forEach((v, k) => all.append(k, v));
        const qs = all.toString();
        return `${toRoot}${page}${qs ? '?' + qs : ''}`;
    }

    // event id -> its (first) slug, made when first needed (a list of many events)
    let slugById = null;
    function slugFor(id) {
        if (!slugById) {
            slugById = new Map();
            for (const k of Object.keys(slugs)) if (!slugById.has(slugs[k])) slugById.set(slugs[k], k);
        }
        return slugById.get(id) || null;
    }

    // URL of a page for another event (by its id), e.g. from the events list
    function eventHref(otherEid, page = 'event.html') {
        const s = slugFor(otherEid);
        return s ? `${toRoot}${s}/${page}` : `${toRoot}${page}?eid=${otherEid}`;
    }

    // Opened as page.html?eid=N for an event with a slug: show the slug form in the
    // address bar (relative URLs still work, the web server maps them back)
    if (qEid && slug && pathSlug !== slug && history.replaceState) {
        try {
            const page = location.pathname.split('/').pop() || 'event.html';
            const u = new URL(href(page, q), location.href);
            u.hash = location.hash;
            history.replaceState(history.state, '', u.href);
            pathSlug = slug;    // relative links now start from /<slug>/
            toRoot = '../';
        } catch (e) { /* e.g. a file: URL */ }
    }

    // The page's event: as above, else the page's default (links then carry it, as before)
    function resolve(dflt) {
        if (!eid) {
            eid = dflt;
            slug = slugOf(eid);
        }
        return eid;
    }

    return { get eid() { return eid; }, get slug() { return slug; }, href, eventHref, resolve,
             get toRoot() { return toRoot; } };
})();
