"""Event sign-on / sign-off, replacing the paper sheet.

An event admin uploads the sailors (name and sail number are public; phone and
emergency contact are admin only) and creates a session per racing session
(date + AM/PM). Sailors with the session's code find themselves by name or sail
number and sign on, then sign off when ashore. The admin board lists who is
still out.

One SQLite database per event, in the event's private (not web served) dir.
Times are server time (UTC epoch seconds); session wall times are entered in the
event's timezone and kept with it.
"""

import csv
import hashlib
import hmac
import io
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from collections import deque
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

NAME_MAX = 100
SAIL_MAX = 20
PHONE_MAX = 40
LABEL_MAX = 60
REASON_MAX = 200
CSV_MAX_BYTES = 1024 * 1024
CSV_MAX_ROWS = 2000

# sailor state in a session
STATES = ('none', 'on', 'off', 'ashore', 'withdrawn')
OUT_STATES = ('on',)            # still on the water

# default session times (event-local HH:MM): sign-on opens, sign-on closes, due ashore
PERIOD_DEFAULTS = {
    'AM': ('07:00', '12:30', '18:00'),
    'PM': ('11:30', '17:00', '20:00'),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sailors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sail_number TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    emergency_name TEXT NOT NULL DEFAULT '',
    emergency_phone TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    sid TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    local_date TEXT NOT NULL,
    period TEXT NOT NULL,
    tz TEXT NOT NULL,
    opens REAL NOT NULL,
    closes REAL NOT NULL,
    due REAL NOT NULL,
    opens_local TEXT NOT NULL,
    closes_local TEXT NOT NULL,
    due_local TEXT NOT NULL,
    code TEXT NOT NULL,
    archived REAL,
    archive_reason TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS roster (
    sid TEXT NOT NULL,
    sailor_id TEXT NOT NULL,
    name TEXT NOT NULL,
    sail_number TEXT NOT NULL,
    PRIMARY KEY (sid, sailor_id)
);
CREATE TABLE IF NOT EXISTS actions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id TEXT NOT NULL UNIQUE,
    sid TEXT NOT NULL,
    sailor_id TEXT NOT NULL,
    action TEXT NOT NULL,
    prev_state TEXT NOT NULL,
    new_state TEXT NOT NULL,
    ts REAL NOT NULL,
    request_id TEXT,
    by TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    late INTEGER NOT NULL DEFAULT 0,
    flag TEXT NOT NULL DEFAULT '',
    device TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    ua TEXT NOT NULL DEFAULT '',
    UNIQUE (sid, request_id)
);
CREATE INDEX IF NOT EXISTS actions_sailor ON actions (sid, sailor_id, seq);
CREATE TABLE IF NOT EXISTS kiosks (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created REAL NOT NULL,
    revoked REAL
);
CREATE TABLE IF NOT EXISTS session_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    sid TEXT NOT NULL,
    ts REAL NOT NULL,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
"""


class SignonError(Exception):
    """A request the store refuses: message for the user, HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def fold(s: str) -> str:
    """Lower case, accents dropped, spaces collapsed: for matching names."""
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return ' '.join(s.lower().split())


def fold_sail(s: str) -> str:
    return re.sub(r'[^0-9A-Z]', '', fold(s).upper())


def clean_text(v, limit: int, what: str, required: bool = False) -> str:
    if v is None:
        v = ''
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        raise SignonError(f"{what} must be text")
    v = ' '.join(str(v).split())
    if any(unicodedata.category(c) == 'Cc' for c in v):
        raise SignonError(f"{what} has control characters")
    if len(v) > limit:
        raise SignonError(f"{what} is too long (max {limit})")
    if required and not v:
        raise SignonError(f"{what} is required")
    return v


def clean_phone(v, what: str) -> str:
    v = clean_text(v, PHONE_MAX, what)
    if v and not re.fullmatch(r'[0-9+()\- .]+', v):
        raise SignonError(f"{what} may only have digits, spaces and + ( ) - .")
    return v


def tel_href(phone: str) -> str:
    return re.sub(r'[^0-9+]', '', phone or '')


def csv_cell(v) -> str:
    """A CSV cell that a spreadsheet won't run as a formula."""
    s = '' if v is None else str(v)
    return "'" + s if s[:1] in ('=', '+', '-', '@', '\t', '\r') else s


def new_code() -> str:
    return f"{secrets.randbelow(10 ** 6):06d}"


def new_id(prefix: str = '') -> str:
    return prefix + secrets.token_urlsafe(9)


class CodeLimiter:
    """Wrong-code limiter: more than LIMIT failures from one address within WINDOW
    seconds blocks it until the window clears. Short, as beach phones share
    carrier addresses."""

    LIMIT = 10
    WINDOW = 300.0
    MAX_KEYS = 10000

    def __init__(self):
        self._fails: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _prune(self, q: deque, now: float):
        while q and now - q[0] > self.WINDOW:
            q.popleft()

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._fails.get(key)
            if not q:
                return False
            self._prune(q, now)
            return len(q) >= self.LIMIT

    def fail(self, key: str):
        now = time.monotonic()
        with self._lock:
            if len(self._fails) >= self.MAX_KEYS:
                for k in [k for k, q in self._fails.items() if not q or now - q[-1] > self.WINDOW]:
                    del self._fails[k]
                if len(self._fails) >= self.MAX_KEYS:
                    oldest = sorted(self._fails, key=lambda k: self._fails[k][-1])[:self.MAX_KEYS // 10]
                    for k in oldest:
                        del self._fails[k]
            q = self._fails.setdefault(key, deque())
            self._prune(q, now)
            q.append(now)


def parse_hhmm(s, what: str) -> tuple[int, int]:
    m = re.fullmatch(r'(\d{1,2}):(\d{2})', str(s or '').strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise SignonError(f"{what} must be HH:MM")
    return int(m.group(1)), int(m.group(2))


def local_to_utc(day: date, hhmm: str, tz: ZoneInfo, what: str) -> float:
    """Event-local wall time to epoch seconds; refuses a time skipped or repeated
    by a daylight saving change."""
    h, mi = parse_hhmm(hhmm, what)
    t = [datetime(day.year, day.month, day.day, h, mi, fold=f, tzinfo=tz) for f in (0, 1)]
    ts = t[0].timestamp()
    if datetime.fromtimestamp(ts, tz).replace(tzinfo=None) != t[0].replace(tzinfo=None):
        raise SignonError(f"{what} {hhmm} doesn't exist on that day (daylight saving change)")
    if t[0].utcoffset() != t[1].utcoffset():
        raise SignonError(f"{what} {hhmm} is repeated by a daylight saving change, pick another time")
    return ts


# CSV header aliases (folded, without punctuation)
CSV_COLUMNS = {
    'name': ('name', 'full name', 'sailor', 'sailor name', 'competitor', 'competitor name'),
    'first': ('first name', 'firstname', 'given name'),
    'last': ('last name', 'lastname', 'surname', 'family name'),
    'sail_number': ('sail number', 'sail no', 'sail', 'sailno', 'sail num', 'sail_number', 'sail nr'),
    'phone': ('phone', 'mobile', 'phone number', 'mobile number', 'mobile phone', 'contact phone'),
    'emergency_name': ('emergency contact', 'emergency name', 'emergency contact name', 'emergency_name'),
    'emergency_phone': ('emergency phone', 'emergency contact phone', 'emergency number',
                        'emergency mobile', 'emergency contact number', 'emergency_phone'),
}

TEMPLATE_CSV = "Name,Sail Number,Phone,Emergency Contact,Emergency Phone\r\n"


def _header_key(h: str) -> str | None:
    f = ' '.join(re.sub(r'[^a-z0-9_]+', ' ', fold(h)).split())
    for k, names in CSV_COLUMNS.items():
        if f in names or f.replace('_', ' ') in names:
            return k
    return None


def parse_csv(text: str) -> tuple[list[dict], dict, list[str]]:
    """Rows {line, name, sail_number, phone, emergency_name, emergency_phone} from a
    sailors CSV, the column mapping used, and per-row errors."""
    if len(text.encode('utf-8')) > CSV_MAX_BYTES:
        raise SignonError("CSV file too large (max 1 MB)")
    text = text.lstrip('﻿')
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    try:
        header = next(reader)
    except StopIteration:
        raise SignonError("CSV file is empty")
    cols: dict[str, int] = {}
    for i, h in enumerate(header):
        k = _header_key(h)
        if k and k not in cols:
            cols[k] = i
    if 'name' not in cols and not ('first' in cols and 'last' in cols):
        raise SignonError("CSV needs a Name column (or First Name and Last Name); "
                          "headers found: " + ', '.join(h.strip() for h in header if h.strip()))
    mapping = {k: header[i].strip() for k, i in cols.items()}
    rows, errors = [], []
    for n, rec in enumerate(reader, start=2):
        if not any(c.strip() for c in rec):
            continue
        if len(rows) >= CSV_MAX_ROWS:
            raise SignonError(f"CSV has more than {CSV_MAX_ROWS} sailors")

        def get(k):
            i = cols.get(k)
            return rec[i] if i is not None and i < len(rec) else ''
        name = get('name') if 'name' in cols else f"{get('first')} {get('last')}"
        try:
            rows.append({
                'line': n,
                'name': clean_text(name, NAME_MAX, 'name', required=True),
                'sail_number': clean_text(get('sail_number'), SAIL_MAX, 'sail number'),
                'phone': clean_phone(get('phone'), 'phone'),
                'emergency_name': clean_text(get('emergency_name'), NAME_MAX, 'emergency contact'),
                'emergency_phone': clean_phone(get('emergency_phone'), 'emergency phone'),
                'has': [k for k in ('sail_number', 'phone', 'emergency_name', 'emergency_phone') if k in cols],
            })
        except SignonError as e:
            errors.append(f"line {n}: {e}")
    return rows, mapping, errors


class SignonStore:
    """Sign-on data for one event. All access is under one lock; SQLite
    transactions make each change all-or-nothing."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.lock = threading.RLock()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as c:
            c.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('PRAGMA synchronous=FULL')
        return c

    class _Tx:
        def __init__(self, store):
            self.store = store

        def __enter__(self):
            self.store.lock.acquire()
            try:
                self.c = self.store._db()
                self.c.execute('BEGIN IMMEDIATE')
            except BaseException:
                self.store.lock.release()
                raise
            return self.c

        def __exit__(self, et, ev, tb):
            try:
                self.c.execute('COMMIT' if et is None else 'ROLLBACK')
            finally:
                self.c.close()
                self.store.lock.release()
            return False

    def tx(self):
        return SignonStore._Tx(self)

    # ---- revision (any sailor change), for import preview/commit ----

    @staticmethod
    def _revision(c) -> int:
        r = c.execute("SELECT v FROM meta WHERE k='sailors_rev'").fetchone()
        return int(r['v']) if r else 0

    @staticmethod
    def _bump(c):
        c.execute("INSERT INTO meta(k, v) VALUES('sailors_rev', '1') "
                  "ON CONFLICT(k) DO UPDATE SET v = CAST(v AS INTEGER) + 1")

    # ---- sailors ----

    def sailors(self) -> dict:
        with self.tx() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM sailors ORDER BY name COLLATE NOCASE")]
            return {"revision": self._revision(c), "sailors": rows}

    def _sync_rosters(self, c, sailor_id: str):
        """A sailor added or changed before racing reaches the sessions not yet
        archived: active ones are added (a late entry can sign on) and their public
        details updated, withdrawn ones removed. Once a sailor has an action in a
        session, that session's entry for them is kept as it was."""
        s = c.execute("SELECT * FROM sailors WHERE id=?", (sailor_id,)).fetchone()
        for (sid,) in c.execute("SELECT sid FROM sessions WHERE archived IS NULL").fetchall():
            if c.execute("SELECT 1 FROM actions WHERE sid=? AND sailor_id=? LIMIT 1", (sid, sailor_id)).fetchone():
                continue
            if s and s['status'] == 'active':
                c.execute("INSERT INTO roster(sid, sailor_id, name, sail_number) VALUES(?,?,?,?) "
                          "ON CONFLICT(sid, sailor_id) DO UPDATE SET name=excluded.name, "
                          "sail_number=excluded.sail_number", (sid, sailor_id, s['name'], s['sail_number']))
            else:
                c.execute("DELETE FROM roster WHERE sid=? AND sailor_id=?", (sid, sailor_id))

    @staticmethod
    def _clean_sailor(d: dict) -> dict:
        status = d.get('status', 'active')
        if status not in ('active', 'withdrawn'):
            raise SignonError("status must be active or withdrawn")
        return {
            'name': clean_text(d.get('name'), NAME_MAX, 'name', required=True),
            'sail_number': clean_text(d.get('sail_number'), SAIL_MAX, 'sail number'),
            'phone': clean_phone(d.get('phone'), 'phone'),
            'emergency_name': clean_text(d.get('emergency_name'), NAME_MAX, 'emergency contact'),
            'emergency_phone': clean_phone(d.get('emergency_phone'), 'emergency phone'),
            'status': status,
        }

    def save_sailor(self, d: dict) -> dict:
        """Add (no id) or update one sailor."""
        s = self._clean_sailor(d)
        with self.tx() as c:
            sid = d.get('id')
            if sid:
                if not c.execute("SELECT 1 FROM sailors WHERE id=?", (sid,)).fetchone():
                    raise SignonError("No such sailor", 404)
                c.execute("UPDATE sailors SET name=?, sail_number=?, phone=?, emergency_name=?, "
                          "emergency_phone=?, status=?, updated=? WHERE id=?",
                          (s['name'], s['sail_number'], s['phone'], s['emergency_name'],
                           s['emergency_phone'], s['status'], time.time(), sid))
            else:
                sid = new_id()
                c.execute("INSERT INTO sailors(id, name, sail_number, phone, emergency_name, "
                          "emergency_phone, status, updated) VALUES(?,?,?,?,?,?,?,?)",
                          (sid, s['name'], s['sail_number'], s['phone'], s['emergency_name'],
                           s['emergency_phone'], s['status'], time.time()))
            self._sync_rosters(c, sid)
            self._bump(c)
            return dict(c.execute("SELECT * FROM sailors WHERE id=?", (sid,)).fetchone())

    def purge_contacts(self) -> int:
        """Blank every sailor's phone and emergency contact (names, sail numbers and
        the action log stay)."""
        with self.tx() as c:
            n = c.execute("UPDATE sailors SET phone='', emergency_name='', emergency_phone='', "
                          "updated=? WHERE phone!='' OR emergency_name!='' OR emergency_phone!=''",
                          (time.time(),)).rowcount
            self._bump(c)
            return n

    @staticmethod
    def _match(rows: list[dict], existing: list) -> list[dict]:
        """Each CSV row against existing sailors: same (no change), update (same
        name and sail number), possible (name or sail number alone matches one
        sailor; the admin decides), or new."""
        by_both, by_name, by_sail = {}, {}, {}
        for s in existing:
            n, sl = fold(s['name']), fold_sail(s['sail_number'])
            by_both.setdefault((n, sl), []).append(s)
            by_name.setdefault(n, []).append(s)
            if sl:
                by_sail.setdefault(sl, []).append(s)
        out, used, seen = [], set(), {}
        for r in rows:
            key = (fold(r['name']), fold_sail(r['sail_number']))
            if key in seen:
                raise SignonError(f"line {r['line']} repeats line {seen[key]} ({r['name']} {r['sail_number']})")
            seen[key] = r['line']
            n, sl = fold(r['name']), fold_sail(r['sail_number'])
            both = [s for s in by_both.get((n, sl), []) if s['id'] not in used]
            r = dict(r)
            if len(both) == 1:
                s = both[0]
                used.add(s['id'])
                r['sailor_id'] = s['id']
                changed = [k for k in r['has'] if (r[k] or '') != (s[k] or '')]
                if s['name'] != r['name']:
                    changed.append('name')
                if s['status'] != 'active':
                    changed.append('status')
                r['match'] = 'update' if changed else 'same'
                r['changes'] = changed
            else:
                cands = {s['id']: s for s in by_name.get(n, []) + by_sail.get(sl, []) if s['id'] not in used}
                if len(both) > 1 or cands:
                    r['match'] = 'possible'
                    r['candidates'] = [{'id': s['id'], 'name': s['name'], 'sail_number': s['sail_number']}
                                       for s in (both or cands.values())]
                else:
                    r['match'] = 'new'
            out.append(r)
        return out

    def import_csv(self, text: str, commit: bool = False, revision: int | None = None,
                   decisions: dict | None = None, withdraw_missing: bool = False) -> dict:
        """Preview (commit False) or apply a sailors CSV. A commit must carry the
        revision its preview was made at and a decision for each possible match
        ('new', 'skip' or a candidate's id)."""
        rows, mapping, errors = parse_csv(text)
        decisions = decisions or {}
        with self.tx() as c:
            rev = self._revision(c)
            existing = [dict(r) for r in c.execute("SELECT * FROM sailors")]
            matched = self._match(rows, existing)
            listed = {r['sailor_id'] for r in matched if r.get('sailor_id')}
            missing = [{'id': s['id'], 'name': s['name'], 'sail_number': s['sail_number']}
                       for s in existing if s['status'] == 'active' and s['id'] not in listed]
            preview = {"revision": rev, "mapping": mapping, "errors": errors,
                       "rows": [{k: v for k, v in r.items() if k != 'has'} for r in matched],
                       "missing": missing}
            if not commit:
                return preview
            if errors:
                raise SignonError("Fix the CSV errors first: " + '; '.join(errors[:5]))
            if revision != rev:
                raise SignonError("The sailor list changed since the preview, preview again", 409)
            now = time.time()
            counts = {'added': 0, 'updated': 0, 'withdrawn': 0, 'skipped': 0}
            targets = {}
            for r in matched:
                t = r.get('sailor_id') if r['match'] in ('same', 'update') else decisions.get(str(r['line']))
                if t and t not in ('new', 'skip'):
                    if t in targets:
                        raise SignonError(f"lines {targets[t]} and {r['line']} are both matched to the same sailor")
                    targets[t] = r['line']
            for r in matched:
                target = None
                if r['match'] in ('same', 'update'):
                    target = r['sailor_id']
                elif r['match'] == 'possible':
                    d = decisions.get(str(r['line']))
                    if d == 'skip':
                        counts['skipped'] += 1
                        continue
                    if d != 'new':
                        if d not in {x['id'] for x in r['candidates']}:
                            raise SignonError(f"line {r['line']}: choose a match, new or skip")
                        target = d
                if target:
                    s = dict(c.execute("SELECT * FROM sailors WHERE id=?", (target,)).fetchone())
                    for k in r['has']:
                        s[k] = r[k]
                    s['name'] = r['name']
                    c.execute("UPDATE sailors SET name=?, sail_number=?, phone=?, emergency_name=?, "
                              "emergency_phone=?, status='active', updated=? WHERE id=?",
                              (s['name'], s['sail_number'], s['phone'], s['emergency_name'],
                               s['emergency_phone'], now, target))
                    listed.add(target)
                    counts['updated'] += r['match'] != 'same'
                else:
                    target = new_id()
                    c.execute("INSERT INTO sailors(id, name, sail_number, phone, emergency_name, "
                              "emergency_phone, status, updated) VALUES(?,?,?,?,?,?,'active',?)",
                              (target, r['name'], r['sail_number'], r['phone'], r['emergency_name'],
                               r['emergency_phone'], now))
                    listed.add(target)
                    counts['added'] += 1
                self._sync_rosters(c, target)
            if withdraw_missing:
                for s in existing:
                    if s['status'] == 'active' and s['id'] not in listed:
                        c.execute("UPDATE sailors SET status='withdrawn', updated=? WHERE id=?", (now, s['id']))
                        self._sync_rosters(c, s['id'])
                        counts['withdrawn'] += 1
            self._bump(c)
            return {"revision": self._revision(c), **counts}

    # ---- sessions ----

    @staticmethod
    def phase(s, now: float | None = None) -> str:
        """upcoming, open (sign on and off), closed (sign off only), archived"""
        now = time.time() if now is None else now
        if s['archived']:
            return 'archived'
        if now < s['opens']:
            return 'upcoming'
        if now < s['closes']:
            return 'open'
        return 'closed'

    def _public_session(self, s, now=None) -> dict:
        return {k: s[k] for k in ('sid', 'label', 'local_date', 'period', 'tz', 'opens', 'closes', 'due',
                                  'opens_local', 'closes_local', 'due_local')} | \
               {'phase': self.phase(s, now), 'overdue': (now or time.time()) >= s['due']}

    def public_sessions(self) -> list[dict]:
        """Sessions a sailor can use now or soon: not archived, from 12 hours before
        sign-on opens until 12 hours after the due time (later, staff sign people off
        on the board), so a session left unarchived doesn't linger in the list."""
        now = time.time()
        with self.tx() as c:
            rows = c.execute("SELECT * FROM sessions WHERE archived IS NULL ORDER BY opens").fetchall()
            return [self._public_session(s, now) for s in rows
                    if s['opens'] - 12 * 3600 <= now <= s['due'] + 12 * 3600]

    def admin_sessions(self) -> list[dict]:
        now = time.time()
        with self.tx() as c:
            out = []
            for s in c.execute("SELECT * FROM sessions ORDER BY opens DESC").fetchall():
                d = self._public_session(s, now) | {'code': s['code'], 'archived': s['archived'],
                                                    'archive_reason': s['archive_reason']}
                d['counts'] = self._counts(c, s['sid'])
                out.append(d)
            return out

    def _times(self, d: dict, tzname: str, base: dict | None = None) -> dict:
        try:
            tz = ZoneInfo(tzname)
        except Exception:
            raise SignonError(f"Event timezone {tzname!r} is not valid")
        try:
            day = date.fromisoformat(str(d.get('local_date') or (base or {}).get('local_date')))
        except ValueError:
            raise SignonError("date must be YYYY-MM-DD")
        period = d.get('period') or (base or {}).get('period') or 'AM'
        if period not in ('AM', 'PM', 'other'):
            raise SignonError("period must be AM, PM or other")
        dflt = PERIOD_DEFAULTS.get(period, PERIOD_DEFAULTS['AM'])
        t = {}
        for i, k in enumerate(('opens', 'closes', 'due')):
            v = d.get(k) or (base or {}).get(k + '_local') or dflt[i]
            parse_hhmm(v, k)
            t[k + '_local'] = '%02d:%02d' % parse_hhmm(v, k)
            t[k] = local_to_utc(day, t[k + '_local'], tz, {'opens': 'sign-on opens', 'closes':
                                'sign-on closes', 'due': 'due ashore'}[k])
        if not t['opens'] < t['closes'] <= t['due']:
            raise SignonError("times must be: sign-on opens < sign-on closes <= due ashore")
        return {'local_date': day.isoformat(), 'period': period, 'tz': tzname, **t}

    def create_session(self, d: dict, tzname: str) -> dict:
        t = self._times(d, tzname)
        label = clean_text(d.get('label'), LABEL_MAX, 'label') or \
            f"{datetime.fromisoformat(t['local_date']).strftime('%a %d %b')} {t['period'] if t['period'] != 'other' else ''}".strip()
        with self.tx() as c:
            base = f"{t['local_date']}-{t['period'].lower()}"
            sid, n = base, 2
            while c.execute("SELECT 1 FROM sessions WHERE sid=?", (sid,)).fetchone():
                sid, n = f"{base}-{n}", n + 1
            c.execute("INSERT INTO sessions(sid, label, local_date, period, tz, opens, closes, due, "
                      "opens_local, closes_local, due_local, code, created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (sid, label, t['local_date'], t['period'], t['tz'], t['opens'], t['closes'], t['due'],
                       t['opens_local'], t['closes_local'], t['due_local'], new_code(), time.time()))
            c.execute("INSERT INTO roster(sid, sailor_id, name, sail_number) "
                      "SELECT ?, id, name, sail_number FROM sailors WHERE status='active'", (sid,))
            self._log(c, sid, 'create', f"{label}, {t['opens_local']}-{t['closes_local']}, due {t['due_local']}")
            return dict(c.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone())

    def _session(self, c, sid: str):
        s = c.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
        if not s:
            raise SignonError("No such sign-on session", 404)
        return s

    def update_session(self, sid: str, d: dict) -> dict:
        with self.tx() as c:
            s = self._session(c, sid)
            if s['archived']:
                raise SignonError("Session is archived, unarchive it first", 409)
            t = self._times({k: d.get(k) for k in ('opens', 'closes', 'due')}, s['tz'], dict(s))
            label = clean_text(d['label'], LABEL_MAX, 'label') if d.get('label') else s['label']
            code = new_code() if d.get('new_code') else s['code']
            if d.get('new_code'):
                self._log(c, sid, 'new code')
            else:
                self._log(c, sid, 'update', f"{label}, {t['opens_local']}-{t['closes_local']}, due {t['due_local']}")
            c.execute("UPDATE sessions SET label=?, opens=?, closes=?, due=?, opens_local=?, closes_local=?, "
                      "due_local=?, code=? WHERE sid=?", (label, t['opens'], t['closes'], t['due'],
                      t['opens_local'], t['closes_local'], t['due_local'], code, sid))
            return dict(c.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone())

    def archive_session(self, sid: str, archive: bool, reason: str = '') -> dict:
        reason = clean_text(reason, REASON_MAX, 'reason')
        with self.tx() as c:
            s = self._session(c, sid)
            if archive:
                out = self._counts(c, sid)['on']
                if out and not reason:
                    raise SignonError(f"{out} sailor(s) are still signed on: sign them off, mark them "
                                      "ashore, or give a reason to archive anyway", 409)
                c.execute("UPDATE sessions SET archived=?, archive_reason=? WHERE sid=?",
                          (time.time(), reason, sid))
            else:
                c.execute("UPDATE sessions SET archived=NULL, archive_reason='' WHERE sid=?", (sid,))
            self._log(c, sid, 'archive' if archive else 'unarchive', reason)
            return dict(c.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone())

    @staticmethod
    def _log(c, sid: str, event: str, detail: str = ''):
        c.execute("INSERT INTO session_log(sid, ts, event, detail) VALUES(?,?,?,?)", (sid, time.time(), event, detail))

    def session_log(self, sid: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM session_log WHERE sid=? ORDER BY seq", (sid,))]

    def delete_session(self, sid: str):
        with self.tx() as c:
            self._session(c, sid)
            if c.execute("SELECT 1 FROM actions WHERE sid=? LIMIT 1", (sid,)).fetchone():
                raise SignonError("Session has sign-ons; archive it instead", 409)
            c.execute("DELETE FROM roster WHERE sid=?", (sid,))
            c.execute("DELETE FROM sessions WHERE sid=?", (sid,))

    # ---- states and actions ----

    @staticmethod
    def _states(c, sid: str) -> dict:
        """sailor_id -> latest action row"""
        return {r['sailor_id']: r for r in c.execute(
            "SELECT a.* FROM actions a JOIN (SELECT sailor_id, MAX(seq) seq FROM actions WHERE sid=? "
            "GROUP BY sailor_id) m ON a.seq = m.seq", (sid,))}

    def _counts(self, c, sid: str) -> dict:
        st = self._states(c, sid)
        counts = {k: 0 for k in STATES}
        for (sailor_id,) in c.execute("SELECT sailor_id FROM roster WHERE sid=?", (sid,)):
            counts[st[sailor_id]['new_state'] if sailor_id in st else 'none'] += 1
        return counts

    # ---- kiosks: shared tablets at the club, allowed into every session without its code ----

    @staticmethod
    def _key_hash(key: str) -> str:
        return hashlib.sha256(key.encode('utf-8')).hexdigest()

    def create_kiosk(self, name: str) -> dict:
        """A new kiosk; its key is returned only here (only a hash is kept)."""
        name = clean_text(name, LABEL_MAX, 'kiosk name', required=True)
        key = secrets.token_urlsafe(24)
        with self.tx() as c:
            kid = new_id('k')
            c.execute("INSERT INTO kiosks(id, name, key_hash, created) VALUES(?,?,?,?)",
                      (kid, name, self._key_hash(key), time.time()))
            return {'id': kid, 'name': name, 'key': key}

    def kiosks(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT id, name, created, revoked FROM kiosks ORDER BY created")]

    def revoke_kiosk(self, kid: str):
        with self.tx() as c:
            if not c.execute("UPDATE kiosks SET revoked=? WHERE id=? AND revoked IS NULL", (time.time(), kid)).rowcount:
                raise SignonError("No such kiosk", 404)

    def check_kiosk(self, key: str) -> dict | None:
        """The kiosk with this key, if it is valid and not revoked."""
        if not key or len(key) > 100:
            return None
        c = self._db()      # a plain read: no write lock, so junk keys can't hold up sign-ons
        try:
            k = c.execute("SELECT id, name FROM kiosks WHERE key_hash=? AND revoked IS NULL",
                          (self._key_hash(key),)).fetchone()
            return dict(k) if k else None
        finally:
            c.close()

    def check_session(self, sid: str) -> dict:
        """The session (public view), for a kiosk."""
        with self.tx() as c:
            s = c.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
            if not s:
                raise SignonError("No such sign-on session", 404)
            if s['archived']:
                raise SignonError("This sign-on session has finished", 409)
            return self._public_session(s)

    def check_code(self, sid: str, code: str) -> dict:
        """The session (public view) if code is its code."""
        with self.tx() as c:
            s = c.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
            if not s or not hmac.compare_digest(str(code or ''), s['code']):
                raise SignonError("Wrong sign-on code", 403)
            if s['archived']:
                raise SignonError("This sign-on session has finished", 409)
            return self._public_session(s)

    def roster(self, sid: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute(
                "SELECT sailor_id AS id, name, sail_number FROM roster WHERE sid=? "
                "ORDER BY name COLLATE NOCASE", (sid,))]

    def sailor_state(self, sid: str, sailor_id: str) -> dict:
        with self.tx() as c:
            if not c.execute("SELECT 1 FROM roster WHERE sid=? AND sailor_id=?", (sid, sailor_id)).fetchone():
                raise SignonError("Not on this session's list", 404)
            a = self._states(c, sid).get(sailor_id)
            m = c.execute("SELECT status FROM sailors WHERE id=?", (sailor_id,)).fetchone()
            return {'state': a['new_state'] if a else 'none', 'ts': a['ts'] if a else None,
                    'late': bool(a['late']) if a else False,
                    'withdrawn': a is not None and a['new_state'] == 'withdrawn' or (m is not None and m['status'] != 'active')}

    def act(self, sid: str, sailor_id: str, action: str, by: str, request_id: str | None = None,
            reason: str = '', device: str = '', ip: str = '', ua: str = '') -> dict:
        """A sign-on/off by the sailor (by='self': action on or off) or a correction
        by an admin (by='admin': any state). Repeating a request_id returns the
        first result."""
        now = time.time()
        reason = clean_text(reason, REASON_MAX, 'reason')
        request_id = clean_text(request_id, 64, 'request id') or None
        device = clean_text(device, 64, 'device')
        with self.tx() as c:
            s = self._session(c, sid)
            # a kiosk revoked since its request was checked can't act (same transaction as the insert)
            if device.startswith('kiosk:') and not c.execute(
                    "SELECT 1 FROM kiosks WHERE id=? AND revoked IS NULL", (device[6:],)).fetchone():
                raise SignonError("This kiosk link is not valid (revoked?)", 403)
            if request_id:
                prev = c.execute("SELECT * FROM actions WHERE sid=? AND request_id=?",
                                 (sid, request_id)).fetchone()
                if prev:
                    if prev['sailor_id'] != sailor_id or prev['action'] != action:
                        raise SignonError("request id reused", 409)
                    return self._result(c, prev, repeated=True)
            if not c.execute("SELECT 1 FROM roster WHERE sid=? AND sailor_id=?", (sid, sailor_id)).fetchone():
                raise SignonError("Not on this session's list, see the race office", 404)
            phase = self.phase(s, now)
            if phase == 'archived':
                raise SignonError("This sign-on session has finished", 409)
            last = self._states(c, sid).get(sailor_id)
            cur = last['new_state'] if last else 'none'
            flag, late = '', 0
            if by == 'self':
                if action not in ('on', 'off'):
                    raise SignonError("action must be on or off")
                if phase == 'upcoming':
                    raise SignonError(f"Sign-on opens at {s['opens_local']}", 409)
                if cur == 'withdrawn':
                    raise SignonError("You are marked withdrawn, see the race office", 409)
                if action == 'on':
                    if c.execute("SELECT status FROM sailors WHERE id=?", (sailor_id,)).fetchone()['status'] != 'active':
                        raise SignonError("You are marked withdrawn, see the race office", 409)
                    if phase != 'open':
                        raise SignonError(f"Sign-on closed at {s['closes_local']}, see the race office", 409)
                    if cur == 'on':
                        return self._result(c, last, repeated=True)
                    new = 'on'
                else:
                    if cur in ('off', 'ashore'):
                        return self._result(c, last, repeated=True)
                    if cur == 'none':
                        flag = 'off_without_on'
                    new = 'off'
                    late = int(now > s['due'])
                if device and not device.startswith('kiosk:'):
                    other = c.execute("SELECT 1 FROM actions WHERE sid=? AND device=? AND sailor_id!=? "
                                      "AND by='self' LIMIT 1", (sid, device, sailor_id)).fetchone()
                    if other:
                        flag = (flag + ' ' if flag else '') + 'device_shared'
            elif by == 'admin':
                if action not in STATES:
                    raise SignonError("action must be one of " + ', '.join(STATES))
                new = action
                late = int(new in ('off', 'ashore') and cur not in ('off', 'ashore') and now > s['due'])
            else:
                raise SignonError("bad actor", 500)
            aid = new_id('a')
            c.execute("INSERT INTO actions(action_id, sid, sailor_id, action, prev_state, new_state, ts, "
                      "request_id, by, reason, late, flag, device, ip, ua) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (aid, sid, sailor_id, action, cur, new, now, request_id, by, reason, late, flag,
                       device, ip[:64], ua[:200]))
            return self._result(c, c.execute("SELECT * FROM actions WHERE action_id=?", (aid,)).fetchone())

    @staticmethod
    def _result(c, a, repeated: bool = False) -> dict:
        return {'state': a['new_state'], 'ts': a['ts'], 'receipt': a['action_id'][-6:].upper(),
                'late': bool(a['late']), 'repeated': repeated}

    def board(self, sid: str) -> dict:
        """Everyone on the session with their state and private details."""
        now = time.time()
        with self.tx() as c:
            s = self._session(c, sid)
            st = self._states(c, sid)
            kiosks = {'kiosk:' + r['id']: r['name'] for r in c.execute("SELECT id, name FROM kiosks")}
            rows = []
            for r in c.execute("SELECT r.sailor_id, r.name, r.sail_number, s.phone, s.emergency_name, "
                               "s.emergency_phone, s.status FROM roster r LEFT JOIN sailors s "
                               "ON s.id = r.sailor_id WHERE r.sid=? ORDER BY r.name COLLATE NOCASE", (sid,)):
                a = st.get(r['sailor_id'])
                rows.append({'id': r['sailor_id'], 'name': r['name'], 'sail_number': r['sail_number'],
                             'phone': r['phone'] or '', 'emergency_name': r['emergency_name'] or '',
                             'emergency_phone': r['emergency_phone'] or '',
                             'state': a['new_state'] if a else 'none', 'ts': a['ts'] if a else None,
                             'by': a['by'] if a else None, 'late': bool(a['late']) if a else False,
                             'flag': a['flag'] if a else '', 'reason': a['reason'] if a else '',
                             'kiosk': kiosks.get(a['device']) if a else None})
            flags = {r['sailor_id']: r['f'] for r in c.execute(
                "SELECT sailor_id, GROUP_CONCAT(DISTINCT flag) f FROM actions WHERE sid=? AND flag!='' "
                "GROUP BY sailor_id", (sid,))}
            for r in rows:
                r['flags'] = sorted(set((flags.get(r['id']) or '').replace(',', ' ').split()))
            return {'session': self._public_session(s, now) | {'code': s['code'], 'archived': s['archived'],
                                                               'archive_reason': s['archive_reason']},
                    'counts': self._counts(c, sid), 'sailors': rows, 'now': now}

    def actions(self, sid: str) -> list[dict]:
        with self.tx() as c:
            self._session(c, sid)
            return [dict(r) for r in c.execute(
                "SELECT a.*, r.name, r.sail_number, k.name AS kiosk FROM actions a LEFT JOIN roster r "
                "ON r.sid = a.sid AND r.sailor_id = a.sailor_id LEFT JOIN kiosks k ON a.device = 'kiosk:' || k.id "
                "WHERE a.sid=? ORDER BY a.seq", (sid,))]

    def export_csv(self, sid: str) -> str:
        b = self.board(sid)
        tz = ZoneInfo(b['session']['tz'])
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(['Name', 'Sail Number', 'State', 'Time', 'Late', 'By', 'Phone',
                    'Emergency Contact', 'Emergency Phone', 'Flags'])
        for r in b['sailors']:
            t = datetime.fromtimestamp(r['ts'], tz).strftime('%Y-%m-%d %H:%M:%S') if r['ts'] else ''
            w.writerow([csv_cell(x) for x in (r['name'], r['sail_number'], r['state'], t,
                                               'late' if r['late'] else '', r['by'] or '', r['phone'],
                                               r['emergency_name'], r['emergency_phone'],
                                               ' '.join(r['flags']))])
        return out.getvalue()


_stores: dict[str, SignonStore] = {}
_stores_lock = threading.Lock()


def get_store(db_path: Path) -> SignonStore:
    key = str(db_path)
    with _stores_lock:
        st = _stores.get(key)
        if st is None:
            st = _stores[key] = SignonStore(db_path)
        return st
