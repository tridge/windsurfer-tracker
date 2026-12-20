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
import ipaddress
import json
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
CSV_MAX_BYTES = 5 * 1024 * 1024
CSV_MAX_ROWS = 10000
SAILS_MAX = 10                  # sail numbers remembered per sailor
SELF_LIST = 'Added at sign-on'  # sailors who add themselves on the sign-on page
SELF_MAX = 1000
SHARED_MAX_BYTES = 5 * 1024 * 1024
# shared lists: <name>.csv files here (e.g. WCAA.csv, kept up to date by the
# association) are offered in every event, read-only, and follow the file
SHARED_LISTS_DIR = Path(__file__).resolve().parent / 'shared_lists'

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
CREATE TABLE IF NOT EXISTS lists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    filename TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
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
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    sailor_id TEXT NOT NULL,
    action TEXT NOT NULL,
    response TEXT NOT NULL,
    ts REAL NOT NULL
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

    def __init__(self, message: str, status: int = 400, data: dict | None = None):
        super().__init__(message)
        self.status = status
        self.data = data or {}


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
    return f"{secrets.randbelow(10 ** 4):04d}"


def ip_bucket(ip: str) -> str:
    """The address a limit counts by: IPv4 as is (IPv4-mapped IPv6 too), IPv6 by its
    /64 (one subscriber's block), anything unparseable as given."""
    try:
        a = ipaddress.ip_address(str(ip).split('%')[0].strip())
    except ValueError:
        return f"raw:{ip}"
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    if a.version == 6:
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


def clean_code(v) -> str:
    """A session code the admin chose: 4 to 8 digits (spaces ignored)."""
    c = re.sub(r'\s', '', str(v or ''))
    if not re.fullmatch(r'[0-9]{4,8}', c):
        raise SignonError("The code must be 4 to 8 digits")
    return c


def new_id(prefix: str = '') -> str:
    return prefix + secrets.token_urlsafe(9)


class CodeLimiter:
    """Wrong-code limiter: more than LIMIT failures from one address within WINDOW
    seconds blocks it until the window clears. Short, as beach phones share
    carrier addresses."""

    LIMIT = 10
    WINDOW = 300.0
    MAX_KEYS = 10000

    def __init__(self, limit: int | None = None, window: float | None = None):
        self.LIMIT = self.LIMIT if limit is None else limit
        self.WINDOW = self.WINDOW if window is None else window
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

    def take(self, key: str) -> bool:
        """Count one use of key if it is under the limit (checked and counted
        under one lock, so concurrent requests can't all get past)."""
        now = time.monotonic()
        with self._lock:
            q = self._fails.get(key)
            if q:
                self._prune(q, now)
                if len(q) >= self.LIMIT:
                    return False
            self._add(key, now)
            return True

    def untake(self, key: str):
        """Give back the latest use of key (what it was for didn't happen)."""
        with self._lock:
            q = self._fails.get(key)
            if q:
                q.pop()

    def fail(self, key: str):
        now = time.monotonic()
        with self._lock:
            self._add(key, now)

    def _add(self, key: str, now: float):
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


# ---- sailor CSV import ----
#
# Headers are matched against glob patterns after folding (lower case, accents
# dropped, punctuation to spaces): the first pattern of a field that matches some
# header wins, and each header is used once. Wildcard patterns only look at short
# headers, so survey questions ("Please specify FIRST and LAST NAME of ...") don't
# match. Fields are assigned in FIELD_ORDER, so "Australian Sailing Number" is the
# member number before sail number gets a look.

FIELD_PATTERNS = {
    'member_id': ['australian sailing number', 'australian sailing id', 'australian sailing no',
                  'as number', 'as no', 'as id', 'member number', 'member no', 'member id',
                  'membership number', 'membership no', 'membership id', 'wcaa number', 'wcaa no',
                  'wcaa id', 'wcaa member number', 'australian sailing *', '* member number',
                  '* membership number', '* member no', '* member id'],
    'emergency_phone': ['emergency phone', 'emergency contact phone', 'emergency contact phone number',
                        'emergency number', 'emergency contact number', 'emergency mobile',
                        'emergency contact mobile', 'emergency phone number', 'next of kin phone',
                        'emergency * phone *', 'emergency * phone', 'emergency * number',
                        'emergency * mobile', 'emergency * mobile *', 'next of kin * phone',
                        'next of kin * number', 'next of kin * mobile', 'nok phone', 'nok * phone'],
    'emergency_name': ['emergency contact', 'emergency contact name', 'emergency name',
                       'emergency contact person', 'emergency contact full name', 'next of kin',
                       'next of kin name', 'nok', 'nok name', 'emergency * name', 'emergency contact *',
                       'emergency * contact'],
    'sail_number': ['sail number', 'sail no', 'sail num', 'sail', 'sail nr', 'sailno', 'sail id',
                    'sail numbers', 'board number', 'sail number *', '* sail number', '* sail no',
                    'sail *'],
    'phone': ['mobile', 'mobile phone', 'mobile number', 'mobile no', 'phone', 'phone number',
              'phone mobile', 'contact number', 'contact phone', 'cell', 'cell phone', 'mobile phone number',
              '* mobile', '* mobile *', 'mobile *', 'phone *'],
    'phone2': ['home phone', 'phone home', 'home number', 'work phone', 'phone work', 'other phone',
               'telephone', 'phone 2', 'landline', '* phone', '* phone *'],
    'name': ['name', 'full name', 'sailor', 'sailor name', 'competitor', 'competitor name', 'helm',
             'helm name', 'skipper', 'skipper name', 'member name', 'member', 'participant',
             'participant name', 'entrant', 'entrant name', 'athlete', 'athlete name', '* full name',
             'full name *'],
    'first': ['first name', 'firstname', 'first', 'given name', 'given names', 'forename', 'forenames',
              '* first name', 'first name *', 'preferred first name'],
    'last': ['last name', 'lastname', 'last', 'surname', 'family name', '* last name', '* surname',
             'last name *', 'surname *'],
}
FIELD_EXCLUDE = {
    'member_id': ['*phone*', '*mobile*', '*emergency*'],
    'emergency_name': ['*phone*', '*number*', '*mobile*', '*email*', '*relationship*', '*address*', '*relation*'],
    'sail_number': ['*australian sailing*', '*member*', '*class*', '*boat name*', '*wcaa*'],
    'phone': ['*emergency*', '*kin*', '*nok*', '*parent*', '*home*', '*work*', '*fax*', '*guardian*'],
    'phone2': ['*emergency*', '*kin*', '*nok*', '*parent*', '*fax*', '*guardian*'],
    'name': ['*emergency*', '*kin*', '*parent*', '*guardian*', '*boat*', '*club*', '*user*', '*team*',
             '*event*', '*class*', '*first*', '*last*', '*surname*', '*email*'],
    'first': ['*emergency*', '*kin*', '*parent*', '*guardian*'],
    'last': ['*emergency*', '*kin*', '*parent*', '*guardian*'],
}
FIELD_ORDER = ['member_id', 'emergency_phone', 'emergency_name', 'sail_number', 'phone', 'phone2',
               'name', 'first', 'last']
FIELD_LABELS = {'name': 'Name', 'first': 'First name', 'last': 'Last name', 'sail_number': 'Sail number',
                'member_id': 'AS Number', 'phone': 'Phone', 'phone2': 'Other phone',
                'emergency_name': 'Emergency contact', 'emergency_phone': 'Emergency phone'}
WILDCARD_MAX_HEADER = 40

TEMPLATE_CSV = "Name,Sail Number,AS Number,Phone,Emergency Contact,Emergency Phone\r\n"


def fold_header(h: str) -> str:
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', fold(h)).split())


def map_headers(headers: list[str]) -> dict[str, int]:
    """field -> column index for a header row"""
    import fnmatch
    folded = [fold_header(h) for h in headers]
    taken, out = set(), {}
    for field in FIELD_ORDER:
        best = None
        for pi, pat in enumerate(FIELD_PATTERNS[field]):
            wild = '*' in pat
            for i, f in enumerate(folded):
                if i in taken or not f:
                    continue
                if wild and (len(f) > WILDCARD_MAX_HEADER or not fnmatch.fnmatchcase(f, pat)):
                    continue
                if not wild and f != pat:
                    continue
                if any(fnmatch.fnmatchcase(f, x) for x in FIELD_EXCLUDE.get(field, ())):
                    continue
                best = i
                break
            if best is not None:
                break
        if best is not None:
            out[field] = best
            taken.add(best)
    return out


def _text(v, limit: int) -> str:
    """A cell as one line of text: control characters (line breaks in a cell) to
    spaces, spaces collapsed, cut to limit."""
    v = ''.join(' ' if unicodedata.category(c) in ('Cc', 'Cf', 'Zl', 'Zp') else c for c in str(v or ''))
    return ' '.join(v.split())[:limit]


def _phone(v) -> str:
    """A phone number from a cell, or '' if it doesn't look like one (fewer than 6
    digits): the first run of phone characters, e.g. "0400 123 456 (mum)"."""
    m = re.search(r'\+?[0-9][0-9 ()\-.]*[0-9]', _text(v, 200))
    p = m.group(0).strip() if m else ''
    return p[:PHONE_MAX] if len(re.sub(r'\D', '', p)) >= 6 else ''


def _sniff_delimiter(line: str) -> str:
    counts = {d: line.count(d) for d in (',', ';', '\t', '|')}
    d = max(counts, key=counts.get)
    return d if counts[d] else ','


def parse_csv(text: str, mapping: dict | None = None) -> dict:
    """A sailors CSV: {headers, mapping (field -> column), rows, warnings, swapped}.
    rows are {line, name, sail_number, member_id, phone, emergency_name,
    emergency_phone, has (fields the file has)}. mapping overrides the detected
    columns (field -> column index, or None to leave a field out)."""
    if len(text.encode('utf-8')) > CSV_MAX_BYTES:
        raise SignonError(f"CSV file too large (max {CSV_MAX_BYTES // (1024 * 1024)} MB)")
    text = text.lstrip('\ufeff')
    # the delimiter and header row: the first of the first ten rows with a name
    # column, read with each delimiter (title rows some exports put above the header
    # are skipped, whatever characters they have); else the first line's delimiter
    first = next((ln for ln in text.splitlines() if ln.strip()), '')
    best = None
    for delim in dict.fromkeys([_sniff_delimiter(first), ',', ';', '\t', '|']):
        try:
            head = list(csv.reader(io.StringIO('\n'.join(text.splitlines()[:40]), newline=''), delimiter=delim))
        except csv.Error:
            continue
        for i, rec in enumerate(head[:10]):
            m = map_headers(rec)
            if 'name' in m or ('first' in m and 'last' in m):
                if best is None or len(m) > len(best[2]):
                    best = (delim, i, m)
                break
    delim = best[0] if best else _sniff_delimiter(first)
    try:
        records = list(csv.reader(io.StringIO(text, newline=''), delimiter=delim))
    except csv.Error as e:
        raise SignonError(f"Can't read the CSV file: {e}")
    hi, cols = None, {}
    for i, rec in enumerate(records[:10]):
        m = map_headers(rec)
        if 'name' in m or ('first' in m and 'last' in m):
            hi, cols = i, m
            break
    if hi is None:
        hi = next((i for i, r in enumerate(records) if any(c.strip() for c in r)), None)
        if hi is None:
            raise SignonError("CSV file is empty")
        cols = map_headers(records[hi])
    headers = [_text(h, 120) for h in records[hi]]
    if mapping:
        cols = {}
        for k, v in mapping.items():
            if k not in FIELD_PATTERNS:
                raise SignonError(f"unknown field {k!r}")
            if v is None or v == '':
                continue
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v < len(headers):
                raise SignonError(f"bad column for {FIELD_LABELS[k]}")
            cols[k] = v
    if 'name' not in cols and not ('first' in cols and 'last' in cols):
        raise SignonError("Choose the column with the sailors' names (or first and last names). "
                          "Columns found: " + ', '.join(h for h in headers if h)[:500])

    def cell(rec, k):
        i = cols.get(k)
        return rec[i] if i is not None and i < len(rec) else ''

    raw = []
    for n, rec in enumerate(records[hi + 1:], start=hi + 2):
        if not any(c.strip() for c in rec):
            continue
        name = cell(rec, 'name') if 'name' in cols else f"{cell(rec, 'first')} {cell(rec, 'last')}"
        raw.append((n, rec, _text(name, NAME_MAX)))
    # "Last, First" names (most of them) are turned round
    comma = re.compile(r'^([^,]+),\s*([^,]+)$')
    named = [r for r in raw if r[2]]
    swapped = 'name' in cols and named and sum(bool(comma.match(r[2])) for r in named) >= len(named) / 2
    rows, warnings, seen = [], [], {}
    for n, rec, name in raw:
        if not name:
            warnings.append(f"line {n}: no name, skipped")
            continue
        if swapped:
            m = comma.match(name)
            if m:
                name = f"{m.group(2).strip()} {m.group(1).strip()}"
        if len(rows) >= CSV_MAX_ROWS:
            raise SignonError(f"CSV has more than {CSV_MAX_ROWS} sailors")
        r = {
            'line': n,
            'name': name,
            'sail_number': _text(cell(rec, 'sail_number'), SAIL_MAX),
            'member_id': _text(cell(rec, 'member_id'), SAIL_MAX),
            'phone': _phone(cell(rec, 'phone')) or _phone(cell(rec, 'phone2')),
            'emergency_name': _text(cell(rec, 'emergency_name'), NAME_MAX),
            'emergency_phone': _phone(cell(rec, 'emergency_phone')),
            'has': [k for k in ('sail_number', 'member_id', 'emergency_name', 'emergency_phone') if k in cols]
                   + (['phone'] if 'phone' in cols or 'phone2' in cols else []),
        }
        # a repeated row: the same member number, or (without one) the same name, sail
        # number and phone (two people of the same name, e.g. parent and child, stay)
        key = ('m', fold_sail(r['member_id'])) if r['member_id'] else \
            ('n', fold(name), fold_sail(r['sail_number']), re.sub(r'\D', '', r['phone']))
        if key in seen:
            warnings.append(f"line {n}: {name} repeats line {seen[key]}, skipped")
            continue
        seen[key] = n
        rows.append(r)
    return {'headers': headers, 'mapping': cols, 'rows': rows, 'warnings': warnings, 'swapped': bool(swapped)}


def sail_norm(s: str) -> str:
    """A sail number for matching: letters and digits only, leading zeros dropped
    ('KA01' and 'KA 1' are the same sail; 'KA 101' and 'US 101' are not)."""
    return re.sub(r'\d+', lambda m: m.group(0).lstrip('0') or '0', fold_sail(s))


def sail_norms(e) -> set:
    """An entry's sail numbers for matching: its sail number and the others it has used
    (not a bare 0)"""
    sails = e.get('sails')
    if isinstance(sails, str):
        sails = load_sails(sails)
    return {k for k in (sail_norm(x) for x in [e.get('sail_number') or ''] + list(sails or []))
            if k and k != '0'}


def sails_shared(a, b) -> bool:
    """A sail number in common: the same, or a bare number and the same number with only
    letters in front (one list leaving the country or class letters off: '808', 'KA 808')"""
    na, nb = sail_norms(a), sail_norms(b)
    if na & nb:
        return True
    bare = lambda x: (m.group(2) if (m := re.fullmatch(r'([A-Z]*)(\d+)', x)) else None)
    return any(x.isdigit() and bare(y) == x for x in na for y in nb) or \
        any(y.isdigit() and bare(x) == y for x in na for y in nb)


def same_person(a, b) -> bool:
    """Are two list entries (from the same list or not: a person can be entered twice, or
    be on several lists) the same person: the same member number when both have one,
    else the same name and a sail number in common (never by name alone), but not two
    entries in one list with different phone numbers. A sailor who said they were someone
    else of the same name when adding themselves (apart) is only merged by member number."""
    ma, mb = fold_sail(a.get('member_id') or ''), fold_sail(b.get('member_id') or '')
    if ma and mb:
        return ma == mb
    if a.get('apart') or b.get('apart'):
        return False
    # in one list, two different phone numbers are two people (kept apart on purpose: an
    # import or the admin adding a second sailor of the same name)
    if a.get('list_id') and a.get('list_id') == b.get('list_id'):
        pa, pb = re.sub(r'\D', '', a.get('phone') or ''), re.sub(r'\D', '', b.get('phone') or '')
        if pa and pb and pa != pb:
            return False
    return fold(a['name']) == fold(b['name']) and sails_shared(a, b)


def load_sails(v) -> list[str]:
    try:
        x = json.loads(v or '[]')
    except ValueError:
        return []
    return [str(y) for y in x if isinstance(y, str) and y] if isinstance(x, list) else []


def add_sails(old: list[str], new: list[str], front: bool) -> list[str]:
    """old with new sail numbers added (at the front: just used; else at the end),
    one of each, at most SAILS_MAX."""
    out = []
    for x in (new + old if front else old + new):
        if x and fold_sail(x) not in {fold_sail(y) for y in out}:
            out.append(x)
    return out[:SAILS_MAX]


def parse_shared(text: str) -> list[dict]:
    """A shared list file: ID, Name, Sail Number, Other Sail Numbers (separated
    by ;), Mobile, and optionally Emergency Contact and Emergency Phone (without
    those columns emergency contacts are left as they are). Rows without an ID
    or name are skipped."""
    rows, seen = [], set()
    rd = csv.DictReader(io.StringIO(text.lstrip('\ufeff')))
    cols = set(rd.fieldnames or [])
    for r in rd:
        ext, name = _text(r.get('ID'), 64), _text(r.get('Name'), NAME_MAX)
        if not ext or not name or ext in seen:
            continue
        seen.add(ext)
        sails = [x for x in (_text(r.get('Sail Number'), SAIL_MAX),
                             *(_text(y, SAIL_MAX) for y in (r.get('Other Sail Numbers') or '').split(';'))) if x]
        rows.append({'ext_id': ext, 'name': name, 'sail_number': sails[0] if sails else '',
                     'extra': sails[1:], 'phone': _phone(r.get('Mobile')),
                     # None: the file has no such column (leave it as it is)
                     'emergency_name': _text(r.get('Emergency Contact'), NAME_MAX)
                     if 'Emergency Contact' in cols else None,
                     'emergency_phone': _phone(r.get('Emergency Phone')) if 'Emergency Phone' in cols else None})
    return rows


class SignonStore:
    """Sign-on data for one event. All access is under one lock; SQLite
    transactions make each change all-or-nothing."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.lock = threading.RLock()
        self._shared_seen = {}      # shared list name -> file identity last synced
        self._sync_lock = threading.Lock()     # one shared-list sync at a time
        db_path.parent.mkdir(parents=True, exist_ok=True)
        c = self._db()
        try:
            c.executescript(SCHEMA)
        finally:
            c.close()
        with self.tx() as c:
            self._migrate(c)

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

    # ---- lists and sailors ----
    #
    # Sailors come in named lists (e.g. "PYC Members", "WCAA"), each loaded from a
    # CSV and switched on or off for the event. Only active sailors of lists that
    # are switched on can sign on. A sailor's status is active, withdrawn, or
    # deleted (their list was deleted but they have sign-on records, which keep
    # their details).

    def _migrate(self, c):
        def add(table, col, decl):
            if col not in {r['name'] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        add('sailors', 'list_id', 'TEXT')
        add('sailors', 'member_id', "TEXT NOT NULL DEFAULT ''")
        add('sailors', 'sails', "TEXT NOT NULL DEFAULT '[]'")      # sail numbers used, latest first
        add('sailors', 'ext_id', "TEXT NOT NULL DEFAULT ''")       # a shared list's own id
        add('lists', 'source', "TEXT NOT NULL DEFAULT ''")         # '', 'self', or 'shared:<name>'
        add('sailors', 'apart', "INTEGER NOT NULL DEFAULT 0")      # said they're not a same-named sailor
        rebuild = False
        # once: a self-added sailor sharing a name with another sailor had said they were
        # someone else before that was kept: kept apart, to be safe (and the live sessions'
        # lists made again, in case they had been merged)
        if not c.execute("SELECT 1 FROM meta WHERE k='apart_backfill'").fetchone():
            c.execute("INSERT INTO meta(k, v) VALUES('apart_backfill', '1')")
            marked = 0
            rows = [dict(r) for r in c.execute("SELECT s.id, s.name, l.source FROM sailors s "
                                               "LEFT JOIN lists l ON l.id = s.list_id")]
            names = {}
            for r in rows:
                names.setdefault(fold(r['name']), []).append(r)
            for same in names.values():
                if len(same) > 1:
                    for r in same:
                        if r['source'] == 'self':
                            marked += c.execute("UPDATE sailors SET apart=1 WHERE id=? AND apart=0",
                                                (r['id'],)).rowcount
            rebuild = marked > 0
        add('lists', 'src_mtime', 'REAL')                          # (unused, early versions)
        add('lists', 'src_key', 'TEXT')                            # the shared file version loaded
        add('actions', 'sail_number', "TEXT NOT NULL DEFAULT ''")  # the sail signed on with
        # the event's sign-on code (was one per session): the newest session's, else random
        if not c.execute("SELECT 1 FROM meta WHERE k='code'").fetchone():
            now = time.time()
            r = c.execute("SELECT code FROM sessions WHERE archived IS NULL AND opens <= ? ORDER BY opens DESC, "
                          "created DESC LIMIT 1", (now,)).fetchone() or \
                c.execute("SELECT code FROM sessions ORDER BY opens DESC, created DESC LIMIT 1").fetchone()
            code = r['code'] if r and re.fullmatch(r'[0-9]{4,8}', r['code'] or '') else new_code()
            c.execute("INSERT INTO meta(k, v) VALUES('code', ?)", (code,))
        if c.execute("SELECT 1 FROM sailors WHERE list_id IS NULL AND status!='deleted' LIMIT 1").fetchone():
            lid = self._new_list(c, 'Sailors')
            c.execute("UPDATE sailors SET list_id=? WHERE list_id IS NULL AND status!='deleted'", (lid,))
            self._rebuild_rosters(c)
        if rebuild:     # (after the other changes: the lists made again with them)
            self._rebuild_rosters(c)

    @staticmethod
    def _new_list(c, name: str, filename: str = '') -> str:
        name = clean_text(name, LABEL_MAX, 'list name', required=True)
        if c.execute("SELECT 1 FROM lists WHERE name=? COLLATE NOCASE", (name,)).fetchone():
            raise SignonError(f"There is already a list called {name!r}", 409)
        lid = new_id('l')
        now = time.time()
        c.execute("INSERT INTO lists(id, name, enabled, filename, created, updated) VALUES(?,?,1,?,?,?)",
                  (lid, name, filename[:200], now, now))
        return lid

    def _list(self, c, lid: str):
        r = c.execute("SELECT * FROM lists WHERE id=?", (lid,)).fetchone()
        if not r:
            raise SignonError("No such list", 404)
        return r

    def lists(self) -> list[dict]:
        with self.tx() as c:
            return self._lists(c)

    @staticmethod
    def _lists(c) -> list[dict]:
        return [dict(r) for r in c.execute(
            "SELECT l.*, (SELECT COUNT(*) FROM sailors s WHERE s.list_id=l.id AND s.status='active') AS active, "
            "(SELECT COUNT(*) FROM sailors s WHERE s.list_id=l.id AND s.status='withdrawn') AS withdrawn, "
            "(SELECT COUNT(*) FROM sailors s WHERE s.list_id=l.id AND s.status='lapsed') AS lapsed "
            "FROM lists l ORDER BY l.created, l.id")]

    @staticmethod
    def _not_shared(lst, what: str):
        if lst['source'].startswith('shared:'):
            raise SignonError(f"{lst['name']} is updated automatically, it can't be {what}", 409)

    def update_list(self, lid: str, d: dict) -> dict:
        with self.tx() as c:
            lst = self._list(c, lid)
            if 'name' in d and d['name'] != lst['name']:
                self._not_shared(lst, 'renamed')
                name = clean_text(d['name'], LABEL_MAX, 'list name', required=True)
                if c.execute("SELECT 1 FROM lists WHERE name=? COLLATE NOCASE AND id!=?", (name, lid)).fetchone():
                    raise SignonError(f"There is already a list called {name!r}", 409)
                c.execute("UPDATE lists SET name=? WHERE id=?", (name, lid))
            if 'enabled' in d:
                c.execute("UPDATE lists SET enabled=? WHERE id=?", (1 if d['enabled'] is True else 0, lid))
                if d['enabled'] is True and lst['source'].startswith('shared:'):
                    c.execute("UPDATE lists SET src_key=NULL WHERE id=?", (lid,))   # load it on the next sync
                    self._shared_seen.pop(lst['source'][7:], None)
            c.execute("UPDATE lists SET updated=? WHERE id=?", (time.time(), lid))
            self._rebuild_rosters(c)
            self._bump(c)
            return dict(self._list(c, lid))

    def delete_list(self, lid: str) -> dict:
        """Delete a list and its sailors. Sailors with sign-on records are kept (as
        deleted, so they can't sign on again, but a sailor still out can sign off
        and staff still have their contact details)."""
        with self.tx() as c:
            lst = self._list(c, lid)
            self._not_shared(lst, 'deleted')
            kept = c.execute("UPDATE sailors SET status='deleted', list_id=NULL, updated=? WHERE list_id=? AND "
                             "id IN (SELECT sailor_id FROM actions)", (time.time(), lid)).rowcount
            gone = c.execute("DELETE FROM sailors WHERE list_id=?", (lid,)).rowcount
            c.execute("DELETE FROM lists WHERE id=?", (lid,))
            self._rebuild_rosters(c)
            self._bump(c)
            return {'deleted': lst['name'], 'sailors': gone + kept, 'kept_with_records': kept}

    def sailors(self) -> dict:
        with self.tx() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT s.*, l.name AS list_name FROM sailors s LEFT JOIN lists l ON l.id = s.list_id "
                "WHERE s.status != 'deleted' ORDER BY s.name COLLATE NOCASE")]
            for r in rows:
                r['sails'] = load_sails(r['sails'])
                r['shared'] = False
            shared = {r['id'] for r in c.execute("SELECT id FROM lists WHERE source LIKE 'shared:%'")}
            for r in rows:
                r['shared'] = r['list_id'] in shared
            return {"revision": self._revision(c), "sailors": rows, "lists": self._lists(c)}

    def _rebuild_rosters(self, c, only_sid: str | None = None, add: bool = True, new: bool = False):
        """Who is on each live session (the sign-on one and upcoming): the active sailors of the lists
        switched on, one entry per person (someone in two lists, by member number or
        name and sail number, comes from the list with their phone and emergency
        contact, else the list loaded first). A sailor with a sign-on record in a
        session keeps that session's entry as it was. With add False sailors are
        only taken off (an unarchived session keeps its list, less anyone no longer
        allowed)."""
        order = {r['id']: i for i, r in enumerate(c.execute(
            "SELECT id FROM lists WHERE enabled=1 ORDER BY created, id"))}
        cand = [dict(r) for r in c.execute(
            "SELECT id, name, sail_number, member_id, list_id, phone, emergency_phone, sails, apart FROM sailors "
            "WHERE status='active'") if r['list_id'] in order]
        cand.sort(key=lambda s: (-bool(s['phone']) - bool(s['emergency_phone']), order[s['list_id']],
                                 fold(s['name']), s['id']))
        live = self._live_sids(c, time.time())      # older sessions keep the list they had
        sids = [only_sid] if new else [x for x in ([only_sid] if only_sid else live) if x in live]
        for sid in sids:
            acted = {r['sailor_id'] for r in c.execute("SELECT DISTINCT sailor_id FROM actions WHERE sid=?", (sid,))}
            kept = {}       # folded name -> entries on the roster, to find the same person
            for r in c.execute("SELECT r.sailor_id, r.name, r.sail_number, COALESCE(s.member_id, '') AS member_id, "
                               "s.list_id, s.sails, s.apart, s.phone FROM roster r LEFT JOIN sailors s ON s.id = r.sailor_id WHERE r.sid=?",
                               (sid,)).fetchall():
                if r['sailor_id'] in acted:
                    kept.setdefault(fold(r['name']), []).append(dict(r))
            by_member = {fold_sail(e['member_id']): e for es in kept.values() for e in es if e['member_id']}
            want = {}
            for s in cand:
                if s['id'] in acted:
                    continue
                m = fold_sail(s['member_id'])
                others = kept.get(fold(s['name']), []) + ([by_member[m]] if m and m in by_member else [])
                if any(same_person(s, o) for o in others):
                    continue
                kept.setdefault(fold(s['name']), []).append(s)
                if m:
                    by_member.setdefault(m, s)
                want[s['id']] = s
            have = {r['sailor_id'] for r in c.execute("SELECT sailor_id FROM roster WHERE sid=?", (sid,))} - acted
            for sailor_id in have - set(want):
                c.execute("DELETE FROM roster WHERE sid=? AND sailor_id=?", (sid, sailor_id))
            for s in want.values():
                if not add and s['id'] not in have:
                    continue
                c.execute("INSERT INTO roster(sid, sailor_id, name, sail_number) VALUES(?,?,?,?) "
                          "ON CONFLICT(sid, sailor_id) DO UPDATE SET name=excluded.name, "
                          "sail_number=excluded.sail_number", (sid, s['id'], s['name'], s['sail_number']))

    @staticmethod
    def _clean_sailor(d: dict) -> dict:
        status = d.get('status', 'active')
        if status not in ('active', 'withdrawn'):
            raise SignonError("status must be active or withdrawn")
        return {
            'name': clean_text(d.get('name'), NAME_MAX, 'name', required=True),
            'sail_number': clean_text(d.get('sail_number'), SAIL_MAX, 'sail number'),
            'member_id': clean_text(d.get('member_id'), SAIL_MAX, 'AS number'),
            'phone': clean_phone(d.get('phone'), 'phone'),
            'emergency_name': clean_text(d.get('emergency_name'), NAME_MAX, 'emergency contact'),
            'emergency_phone': clean_phone(d.get('emergency_phone'), 'emergency phone'),
            'status': status,
            'sails': None if d.get('sails') is None else add_sails([], [
                clean_text(x, SAIL_MAX, 'sail number') for x in
                (d['sails'] if isinstance(d['sails'], list) else str(d['sails']).split(','))], front=False),
        }

    def save_sailor(self, d: dict) -> dict:
        """Add (no id; into list_id, or a new list "Added by hand") or update one sailor."""
        s = self._clean_sailor(d)
        with self.tx() as c:
            sid = d.get('id')
            if sid:
                cur = c.execute("SELECT s.*, l.source FROM sailors s LEFT JOIN lists l ON l.id = s.list_id "
                                "WHERE s.id=? AND s.status!='deleted'", (sid,)).fetchone()
                if not cur:
                    raise SignonError("No such sailor", 404)
                if (cur['source'] or '').startswith('shared:'):
                    # name, sail number, member number and phone come from the shared file
                    for k in ('name', 'sail_number', 'member_id', 'phone'):
                        s[k] = cur[k]
                    if cur['status'] == 'lapsed' and s['status'] == 'active':
                        s['status'] = 'lapsed'

                c.execute("UPDATE sailors SET name=?, sail_number=?, member_id=?, phone=?, emergency_name=?, "
                          "emergency_phone=?, status=?, updated=? WHERE id=?",
                          (s['name'], s['sail_number'], s['member_id'], s['phone'], s['emergency_name'],
                           s['emergency_phone'], s['status'], time.time(), sid))
                if s['sails'] is not None:
                    c.execute("UPDATE sailors SET sails=? WHERE id=?", (json.dumps(s['sails']), sid))
            else:
                lid = d.get('list_id')
                if lid:
                    self._list(c, lid)
                else:
                    r = c.execute("SELECT id FROM lists WHERE name='Added by hand'").fetchone()
                    lid = r['id'] if r else self._new_list(c, 'Added by hand')
                sid = new_id()
                c.execute("INSERT INTO sailors(id, name, sail_number, member_id, phone, emergency_name, "
                          "emergency_phone, status, updated, list_id, sails) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (sid, s['name'], s['sail_number'], s['member_id'], s['phone'], s['emergency_name'],
                           s['emergency_phone'], s['status'], time.time(), lid, json.dumps(s['sails'] or [])))
            self._rebuild_rosters(c)
            self._bump(c)
            r = dict(c.execute("SELECT * FROM sailors WHERE id=?", (sid,)).fetchone())
            r['sails'] = load_sails(r['sails'])
            return r

    def purge_contacts(self) -> int:
        """Blank every sailor's phone and emergency contact (names, sail numbers and
        the action log stay). Shared lists are switched off, so they don't bring
        phone numbers back."""
        with self.tx() as c:
            if c.execute("UPDATE lists SET enabled=0 WHERE source LIKE 'shared:%' AND enabled=1").rowcount:
                self._rebuild_rosters(c)
            n = c.execute("UPDATE sailors SET phone='', emergency_name='', emergency_phone='', "
                          "updated=? WHERE phone!='' OR emergency_name!='' OR emergency_phone!=''",
                          (time.time(),)).rowcount
            self._bump(c)
            return n

    @staticmethod
    def _match(rows: list[dict], existing: list) -> list[dict]:
        """Each CSV row against the list's existing sailors: same (no change) or
        update when the member number matches, or (without one) name and sail
        number; possible when only the name or sail number matches (the admin
        decides); else new."""
        by_member, by_both, by_name, by_sail = {}, {}, {}, {}
        for s in existing:
            n, sl = fold(s['name']), fold_sail(s['sail_number'])
            if s['member_id']:
                by_member.setdefault(fold_sail(s['member_id']), []).append(s)
            by_both.setdefault((n, sl), []).append(s)
            by_name.setdefault(n, []).append(s)
            if sl:
                by_sail.setdefault(sl, []).append(s)
        out, used = [], set()
        for r in rows:
            n, sl = fold(r['name']), fold_sail(r['sail_number'])
            m = fold_sail(r['member_id'])
            exact = [s for s in by_member.get(m, []) if s['id'] not in used] if m else []
            if not exact:
                exact = [s for s in by_both.get((n, sl), []) if s['id'] not in used
                         and not (m and s['member_id'] and fold_sail(s['member_id']) != m)]
            r = dict(r)
            if len(exact) == 1:
                s = exact[0]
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
                if len(exact) > 1 or cands:
                    r['match'] = 'possible'
                    r['candidates'] = [{'id': s['id'], 'name': s['name'], 'sail_number': s['sail_number']}
                                       for s in (exact or cands.values())]
                else:
                    r['match'] = 'new'
            out.append(r)
        return out

    def import_csv(self, text: str, list_id: str | None = None, list_name: str = '', filename: str = '',
                   mapping: dict | None = None, commit: bool = False, revision: int | None = None,
                   decisions: dict | None = None, withdraw_missing: bool = False) -> dict:
        """Preview (commit False) or load a sailors CSV into a list: an existing one
        (list_id: its sailors are matched and updated) or a new one (list_name). A
        commit must carry the revision its preview was made at and a decision for
        each possible match ('new', 'skip' or a candidate's id)."""
        p = parse_csv(text, mapping)
        decisions = decisions or {}
        with self.tx() as c:
            rev = self._revision(c)
            if list_id:
                lst = self._list(c, list_id)
                self._not_shared(lst, 'uploaded into')
                existing = [dict(r) for r in c.execute(
                    "SELECT * FROM sailors WHERE list_id=? AND status!='deleted'", (list_id,))]
            else:
                lst = None
                list_name = clean_text(list_name, LABEL_MAX, 'list name', required=True)
                if c.execute("SELECT 1 FROM lists WHERE name=? COLLATE NOCASE", (list_name,)).fetchone():
                    raise SignonError(f"There is already a list called {list_name!r}: upload into it, "
                                      "or choose another name", 409)
                existing = []
            matched = self._match(p['rows'], existing)
            listed = {r['sailor_id'] for r in matched if r.get('sailor_id')}
            missing = [{'id': s['id'], 'name': s['name'], 'sail_number': s['sail_number']}
                       for s in existing if s['status'] == 'active' and s['id'] not in listed]
            preview = {"revision": rev, "headers": p['headers'], "mapping": p['mapping'],
                       "fields": FIELD_LABELS, "warnings": p['warnings'], "swapped": p['swapped'],
                       "list": dict(lst) if lst else {'name': list_name},
                       "rows": [{k: v for k, v in r.items() if k != 'has'} for r in matched],
                       "missing": missing}
            if not commit:
                return preview
            if revision != rev:
                raise SignonError("The sailor lists changed since the preview, preview again", 409)
            now = time.time()
            counts = {'added': 0, 'updated': 0, 'withdrawn': 0, 'skipped': 0}
            targets = {}
            for r in matched:
                t = r.get('sailor_id') if r['match'] in ('same', 'update') else decisions.get(str(r['line']))
                if t and t not in ('new', 'skip'):
                    if t in targets:
                        raise SignonError(f"lines {targets[t]} and {r['line']} are both matched to the same sailor")
                    targets[t] = r['line']
            if lst:
                lid = lst['id']
                c.execute("UPDATE lists SET updated=?, filename=? WHERE id=?", (now, filename[:200], lid))
            else:
                lid = self._new_list(c, list_name, filename)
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
                    c.execute("UPDATE sailors SET name=?, sail_number=?, member_id=?, phone=?, emergency_name=?, "
                              "emergency_phone=?, status='active', updated=? WHERE id=?",
                              (s['name'], s['sail_number'], s['member_id'], s['phone'], s['emergency_name'],
                               s['emergency_phone'], now, target))
                    listed.add(target)
                    counts['updated'] += r['match'] != 'same'
                else:
                    target = new_id()
                    c.execute("INSERT INTO sailors(id, name, sail_number, member_id, phone, emergency_name, "
                              "emergency_phone, status, updated, list_id) VALUES(?,?,?,?,?,?,?,'active',?,?)",
                              (target, r['name'], r['sail_number'], r['member_id'], r['phone'],
                               r['emergency_name'], r['emergency_phone'], now, lid))
                    listed.add(target)
                    counts['added'] += 1
            if withdraw_missing:
                for s in existing:
                    if s['status'] == 'active' and s['id'] not in listed:
                        c.execute("UPDATE sailors SET status='withdrawn', updated=? WHERE id=?", (now, s['id']))
                        counts['withdrawn'] += 1
            self._rebuild_rosters(c)
            self._bump(c)
            return {"revision": self._revision(c), "list_id": lid, **counts}

    # ---- shared lists (e.g. WCAA members, a file kept up to date by the association) ----

    def sync_shared(self, folder: Path | None = None):
        """Offer each <name>.csv in folder as a list (off until ticked) and, for a
        ticked one, follow the file: new people added, changes taken, people gone
        from it marked lapsed (and back to active if they return). Sail numbers
        sailors have used are kept. A file is only read when it changed, and
        before taking the store lock; one sync runs at a time."""
        folder = SHARED_LISTS_DIR if folder is None else folder
        if not self._sync_lock.acquire(timeout=2):
            return      # another request is still syncing: go on with the lists as they are
        try:
            self._sync_shared(folder)
        finally:
            self._sync_lock.release()

    def _sync_shared(self, folder: Path):
        try:
            files = sorted(f for f in folder.iterdir() if f.suffix.lower() == '.csv' and f.is_file())
        except OSError:
            return
        # the file's identity (changes on any rewrite: ctime and inode can't be kept
        # by a copy) for skipping unchanged files; its content digest is what's loaded
        ident = lambda st: f"{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_ino}:{st.st_size}"
        for f in files:
            name = f.stem[:LABEL_MAX]
            try:
                st = f.stat()
                fid = ident(st)
                if self._shared_seen.get(name) == fid:
                    continue
                if st.st_size > SHARED_MAX_BYTES:
                    raise OSError(f"{f.name} is too big")
                with open(f, 'rb') as fh:
                    data = fh.read(SHARED_MAX_BYTES + 1)
                if ident(f.stat()) != fid or len(data) != st.st_size:
                    continue        # changing as we read: next time
            except OSError:
                continue
            key = hashlib.sha256(data).hexdigest()
            rows = parse_shared(data.decode('utf-8', errors='replace'))
            with self.tx() as c:
                lst = c.execute("SELECT * FROM lists WHERE source=?", ('shared:' + name,)).fetchone()
                if not lst:
                    label = name
                    if c.execute("SELECT 1 FROM lists WHERE name=? COLLATE NOCASE", (label,)).fetchone():
                        label = f"{name} (shared)"
                    lid = self._new_list(c, label)
                    c.execute("UPDATE lists SET enabled=0, source=? WHERE id=?", ('shared:' + name, lid))
                    self._bump(c)
                    lst = self._list(c, lid)
                if lst['enabled'] and lst['src_key'] != key and rows:   # an empty or broken file never lapses everyone
                    self._apply_shared(c, lst['id'], rows)
                    c.execute("UPDATE lists SET src_key=?, updated=? WHERE id=?", (key, time.time(), lst['id']))
                # under the store lock, so ticking the list (which clears this) can't be lost
                self._shared_seen[name] = fid

    def _apply_shared(self, c, lid: str, rows: list[dict]):
        now = time.time()
        have = {r['ext_id']: dict(r) for r in c.execute(
            "SELECT * FROM sailors WHERE list_id=? AND status!='deleted' AND ext_id!=''", (lid,))}
        for r in rows:
            s = have.pop(r['ext_id'], None)
            if s:
                sails = add_sails(load_sails(s['sails']), [r['sail_number'], *r['extra']], front=False)
                status = 'active' if s['status'] == 'lapsed' else s['status']
                em = (s['emergency_name'] if r['emergency_name'] is None else r['emergency_name'],
                      s['emergency_phone'] if r['emergency_phone'] is None else r['emergency_phone'])
                if (s['name'], s['sail_number'], s['phone'], load_sails(s['sails']), s['status'],
                        s['emergency_name'], s['emergency_phone']) != \
                        (r['name'], r['sail_number'], r['phone'], sails, status, *em):
                    c.execute("UPDATE sailors SET name=?, sail_number=?, phone=?, sails=?, status=?, "
                              "emergency_name=?, emergency_phone=?, updated=? WHERE id=?",
                              (r['name'], r['sail_number'], r['phone'], json.dumps(sails), status, *em,
                               now, s['id']))
            else:
                em = (r['emergency_name'] or '', r['emergency_phone'] or '')
                c.execute("INSERT INTO sailors(id, name, sail_number, phone, sails, ext_id, status, updated, list_id, "
                          "emergency_name, emergency_phone) VALUES(?,?,?,?,?,?,'active',?,?,?,?)",
                          (new_id(), r['name'], r['sail_number'], r['phone'],
                           json.dumps(add_sails([], [r['sail_number'], *r['extra']], front=False)),
                           r['ext_id'], now, lid, *em))
        for s in have.values():
            if s['status'] == 'active':
                c.execute("UPDATE sailors SET status='lapsed', updated=? WHERE id=?", (now, s['id']))
        self._rebuild_rosters(c)
        self._bump(c)

    # ---- sessions ----

    # One session at a time takes sign-ons: of all sessions (archived too), the one that
    # opened last. If that one is archived nobody can sign on until a newer one opens
    # (never falling back to an older one). Every other unarchived session takes only
    # sign-offs, until it is archived. The page stops mentioning an older session 12 hours
    # after its due time unless someone is still out in it.
    SIGNOFF_HOURS = 12

    @staticmethod
    def phase(s, now: float | None = None) -> str:
        """upcoming, open (sign on and off), closed (sign off only), archived (by its own times)"""
        now = time.time() if now is None else now
        if s['archived']:
            return 'archived'
        if now < s['opens']:
            return 'upcoming'
        if now < s['closes']:
            return 'open'
        return 'closed'

    @staticmethod
    def _signon_session(c, now: float):
        """The session that opened last (archived or not), or None."""
        return c.execute("SELECT * FROM sessions WHERE opens <= ? ORDER BY opens DESC, created DESC LIMIT 1",
                         (now,)).fetchone()

    def _role(self, s, cur, now: float) -> str:
        """signon (the session taking sign-ons, open or closed), signoff (an older one
        still taking sign-offs), upcoming or archived"""
        if s['archived']:
            return 'archived'
        if now < s['opens']:
            return 'upcoming'
        if cur is not None and s['sid'] == cur['sid']:
            return 'signon'
        return 'signoff'

    def _live_sids(self, c, now: float) -> set:
        """Sessions whose lists follow list changes and new sailors: the sign-on session
        and upcoming ones; older sessions keep the list they had."""
        cur = self._signon_session(c, now)
        sids = {r['sid'] for r in c.execute("SELECT sid FROM sessions WHERE archived IS NULL AND opens > ?", (now,))}
        if cur is not None and not cur['archived']:
            sids.add(cur['sid'])
        return sids

    def _signoff_sids(self, c, now: float) -> list:
        """Unarchived sessions still taking sign-offs (the sign-on session included)."""
        cur = self._signon_session(c, now)
        return [r['sid'] for r in c.execute("SELECT * FROM sessions WHERE archived IS NULL AND opens <= ?", (now,))
                if self._role(r, cur, now) in ('signon', 'signoff')]

    def _public_session(self, s, now=None) -> dict:
        return {k: s[k] for k in ('sid', 'label', 'local_date', 'period', 'tz', 'opens', 'closes', 'due',
                                  'opens_local', 'closes_local', 'due_local')} | \
               {'phase': self.phase(s, now), 'overdue': (now or time.time()) >= s['due']}

    def status(self) -> dict:
        """What the sign-on page and event home show (no code needed): the sign-on
        session (and whether sign-on is open), the next session if none has opened or
        the sign-on one has finished, and older sessions still taking sign-offs."""
        now = time.time()
        with self.tx() as c:
            cur = self._signon_session(c, now)
            signon = None
            if cur is not None and not cur['archived']:
                signon = self._public_session(cur, now) | {'open': cur['opens'] <= now < cur['closes']}
            nxt = c.execute("SELECT * FROM sessions WHERE archived IS NULL AND opens > ? ORDER BY opens LIMIT 1",
                            (now,)).fetchone()
            # sessions with someone still out (their latest state on), in one query
            out = {r['sid'] for r in c.execute(
                "SELECT a.sid FROM actions a JOIN (SELECT sid, sailor_id, MAX(seq) seq FROM actions "
                "GROUP BY sid, sailor_id) m ON a.seq = m.seq WHERE a.new_state='on'")}
            older = [self._public_session(r, now) for r in c.execute(
                "SELECT * FROM sessions WHERE archived IS NULL AND opens <= ? ORDER BY opens", (now,))
                if self._role(r, cur, now) == 'signoff' and
                (now <= r['due'] + self.SIGNOFF_HOURS * 3600 or r['sid'] in out)]
            return {'signon': signon,
                    'next': self._public_session(nxt, now) if nxt and nxt['opens'] - 24 * 3600 <= now else None,
                    'signoff': older}

    def admin_sessions(self) -> list[dict]:
        now = time.time()
        with self.tx() as c:
            cur = self._signon_session(c, now)
            out = []
            for s in c.execute("SELECT * FROM sessions ORDER BY opens DESC").fetchall():
                d = self._public_session(s, now) | {'archived': s['archived'], 'archive_reason': s['archive_reason'],
                                                    'role': self._role(s, cur, now)}
                d['counts'] = self._counts(c, s['sid'])
                out.append(d)
            return out

    # ---- the event's sign-on code ----

    def code(self) -> str:
        with self.tx() as c:
            return c.execute("SELECT v FROM meta WHERE k='code'").fetchone()['v']

    def set_code(self, code=None) -> str:
        """A new event code: the one given (4-8 digits) or 4 random digits."""
        new = clean_code(code) if str(code or '').strip() else new_code()
        with self.tx() as c:
            c.execute("INSERT INTO meta(k, v) VALUES('code', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (new,))
        return new

    def check_code(self, code: str):
        """Raises unless code is the event's sign-on code."""
        if not hmac.compare_digest(str(code or ''), self.code()):
            raise SignonError("Wrong sign-on code", 403)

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
        """A new session (the event's code is used for all of them)."""
        t = self._times(d, tzname)
        code = ''     # (sessions no longer have codes of their own)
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
                       t['opens_local'], t['closes_local'], t['due_local'], code, time.time()))
            self._rebuild_rosters(c, sid, new=True)     # its first list, even if back-dated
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
            code = s['code']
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
                self._rebuild_rosters(c, sid)    # brought up to date if current or upcoming (older ones stay as they were)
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

    # ---- the sign-on page (with the event code or a kiosk key) ----
    #
    # The page never names a session: signing on goes to the sign-on session, signing off
    # to every session the person is still on in. A person is their list entry, or an
    # entry that is the same person by member number, else name and sail number (never
    # by name alone).

    @staticmethod
    def _roster_rows(c, sid: str) -> list[dict]:
        return [dict(r) for r in c.execute(
            "SELECT r.sailor_id AS id, r.name, r.sail_number, s.member_id, s.list_id, s.sails, s.status, s.apart, s.phone "
            "FROM roster r LEFT JOIN sailors s ON s.id = r.sailor_id WHERE r.sid=? ORDER BY r.name COLLATE NOCASE",
            (sid,))]

    @staticmethod
    def _same(a: dict, b: dict) -> bool:
        return a['id'] == b['id'] or same_person(a, b)

    @classmethod
    def _mine(cls, me: dict, rows: list) -> dict | None:
        """me's entry in rows: their own if it is there, else the same person's"""
        return next((r for r in rows if r['id'] == me['id']), None) or next((r for r in rows if cls._same(me, r)), None)

    def _page_state(self, c, now: float):
        """(sign-on session if it takes sign-ons or sign-offs, its rows, older sessions
        still taking sign-offs with their rows and states)"""
        cur = self._signon_session(c, now)
        sids = self._signoff_sids(c, now)
        live = cur if cur is not None and cur['sid'] in sids else None
        rows = self._roster_rows(c, live['sid']) if live else []
        older = []
        for sid in sids:
            if live and sid == live['sid']:
                continue
            older.append((self._session(c, sid), self._roster_rows(c, sid), self._states(c, sid)))
        return live, rows, older

    def page_roster(self) -> dict:
        """Who can use the sign-on page: the sign-on session's list, and anyone still on
        in an older session (who may since have left the lists) so they can sign off."""
        now = time.time()
        with self.tx() as c:
            live, rows, older = self._page_state(c, now)
            out = [{'id': r['id'], 'name': r['name'], 'sail_number': r['sail_number'],
                    'sails': load_sails(r['sails'])} for r in rows]
            seen = list(rows)
            for s, srows, st in older:
                for r in srows:
                    if st.get(r['id']) is not None and st[r['id']]['new_state'] == 'on' and \
                            not any(self._same(r, x) for x in seen):
                        seen.append(r)
                        out.append({'id': r['id'], 'name': r['name'], 'sail_number': r['sail_number'],
                                    'sails': load_sails(r['sails']), 'out_from': s['label']})
            out.sort(key=lambda x: fold(x['name']))
            return {'sailors': out}

    def _me(self, c, sailor_id: str, live, rows, older) -> dict:
        """The person for a list entry shown on the page (404 if it isn't)."""
        for r in rows:
            if r['id'] == sailor_id:
                return r
        for s, srows, st in older:
            for r in srows:
                if r['id'] == sailor_id and st.get(r['id']) is not None and st[r['id']]['new_state'] == 'on':
                    return r
        if not live:
            raise SignonError("No sign-on session open now", 409)
        raise SignonError("Not on the list, see the race office", 404)

    def page_sailor(self, sailor_id: str) -> dict:
        """A person's state for the sign-on page: in the sign-on session, whether it
        takes sign-ons now, and older sessions they are still on in."""
        now = time.time()
        with self.tx() as c:
            live, rows, older = self._page_state(c, now)
            me = self._me(c, sailor_id, live, rows, older)
            mine = self._mine(me, rows)
            a = self._states(c, live['sid']).get(mine['id']) if live and mine else None
            still = [{'label': s['label'], 'ts': st[r['id']]['ts']} for s, srows, st in older for r in srows
                     if self._same(me, r) and st.get(r['id']) is not None and st[r['id']]['new_state'] == 'on']
            return {'state': a['new_state'] if a else 'none', 'ts': a['ts'] if a else None,
                    'late': bool(a['late']) if a else False,
                    'withdrawn': (a is not None and a['new_state'] == 'withdrawn') or (me.get('status') or 'active') != 'active',
                    'on_list': mine is not None,
                    'signon_open': bool(live and mine and live['opens'] <= now < live['closes']),
                    'still_on': still}

    def _insert_action(self, c, sid, sailor_id, action, cur, new, now, request_id, by, reason, late, flag,
                       device, ip, ua, sail_number):
        if new == 'on' and sail_number:       # remembered for them, first choice next time
            m = c.execute("SELECT sails FROM sailors WHERE id=?", (sailor_id,)).fetchone()
            if m:
                c.execute("UPDATE sailors SET sails=? WHERE id=?",
                          (json.dumps(add_sails(load_sails(m['sails']), [sail_number], front=True)), sailor_id))
        else:
            sail_number = ''
        aid = new_id('a')
        c.execute("INSERT INTO actions(action_id, sid, sailor_id, action, prev_state, new_state, ts, "
                  "request_id, by, reason, late, flag, device, ip, ua, sail_number) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (aid, sid, sailor_id, action, cur, new, now, request_id, by, reason, late, flag,
                   device, ip[:64], ua[:200], sail_number))
        return c.execute("SELECT * FROM actions WHERE action_id=?", (aid,)).fetchone()

    def page_act(self, sailor_id: str, action: str, request_id: str | None = None, device: str = '',
                 ip: str = '', ua: str = '', sail_number: str = '') -> dict:
        """A sailor signs on (into the sign-on session, with their sail number, which is
        remembered) or off (in every session they are still on in, each late or not by
        its own due time; if on in none, recorded in the sign-on session). All in one
        transaction; repeating a request_id returns the first answer."""
        now = time.time()
        sail_number = clean_text(sail_number, SAIL_MAX, 'sail number')
        request_id = clean_text(request_id, 64, 'request id') or None
        device = clean_text(device, 64, 'device')
        if action not in ('on', 'off'):
            raise SignonError("action must be on or off")
        with self.tx() as c:
            # a kiosk revoked since its request was checked can't act (same transaction as the insert)
            if device.startswith('kiosk:') and not c.execute(
                    "SELECT 1 FROM kiosks WHERE id=? AND revoked IS NULL", (device[6:],)).fetchone():
                raise SignonError("This kiosk link is not valid (revoked?)", 403)
            if request_id:
                prev = c.execute("SELECT * FROM requests WHERE request_id=?", (request_id,)).fetchone()
                if prev:
                    if prev['sailor_id'] != sailor_id or prev['action'] != action:
                        raise SignonError("request id reused", 409)
                    return json.loads(prev['response']) | {'repeated': True}
            live, rows, older = self._page_state(c, now)
            me = self._me(c, sailor_id, live, rows, older)
            mine = self._mine(me, rows)
            done = []       # (session, action row)

            def flags(sid, pid, flag):
                if device and not device.startswith('kiosk:') and c.execute(
                        "SELECT 1 FROM actions WHERE sid=? AND device=? AND sailor_id!=? AND by='self' LIMIT 1",
                        (sid, device, pid)).fetchone():
                    flag = (flag + ' ' if flag else '') + 'device_shared'
                return flag

            if action == 'on':
                if not live or not mine:
                    raise SignonError("No sign-on session open now" if not live
                                      else "Not on this session's list, see the race office", 409 if not live else 404)
                if not live['opens'] <= now < live['closes']:
                    raise SignonError(f"Sign-on closed at {live['closes_local']}, see the race office", 409)
                last = self._states(c, live['sid']).get(mine['id'])
                cur = last['new_state'] if last else 'none'
                if cur == 'withdrawn' or (mine.get('status') or 'active') != 'active':
                    raise SignonError("You are marked withdrawn, see the race office", 409)
                if not fold_sail(sail_number):
                    raise SignonError("Enter your sail number")
                if cur == 'on':
                    done.append((live, last))
                else:
                    done.append((live, self._insert_action(c, live['sid'], mine['id'], 'on', cur, 'on', now, request_id,
                                                           'self', '', 0, flags(live['sid'], mine['id'], ''),
                                                           device, ip, ua, sail_number)))
            else:
                targets = []
                if live and mine:
                    targets.append((live, mine['id'], self._states(c, live['sid'])))
                for s, srows, st in older:
                    for r in srows:
                        if self._same(me, r):
                            targets.append((s, r['id'], st))
                on = [(s, pid, st) for s, pid, st in targets if st.get(pid) is not None and st[pid]['new_state'] == 'on']
                for s, pid, st in on:
                    done.append((s, self._insert_action(c, s['sid'], pid, 'off', 'on', 'off', now, request_id, 'self', '',
                                                        int(now > s['due']), flags(s['sid'], pid, ''), device, ip, ua, '')))
                if not on:
                    if not live or not mine:
                        raise SignonError("You are not signed on", 409)
                    last = self._states(c, live['sid']).get(mine['id'])
                    cur = last['new_state'] if last else 'none'
                    if cur == 'withdrawn':
                        raise SignonError("You are marked withdrawn, see the race office", 409)
                    if cur in ('off', 'ashore'):
                        done.append((live, last))
                    else:
                        done.append((live, self._insert_action(
                            c, live['sid'], mine['id'], 'off', cur, 'off', now, request_id, 'self', '',
                            int(now > live['due']), flags(live['sid'], mine['id'], 'off_without_on'), device, ip, ua, '')))
            res = {'state': done[0][1]['new_state'], 'ts': done[0][1]['ts'],
                   'receipt': done[0][1]['action_id'][-6:].upper(),
                   'late': any(bool(a['late']) for _, a in done), 'repeated': False,
                   'sail_number': done[0][1]['sail_number'],
                   'sessions': [{'label': s['label'], 'receipt': a['action_id'][-6:].upper(), 'late': bool(a['late'])}
                                for s, a in done]}
            if request_id:
                c.execute("INSERT INTO requests(request_id, sailor_id, action, response, ts) VALUES(?,?,?,?,?)",
                          (request_id, sailor_id, action, json.dumps(res), now))
            return res

    def act(self, sid: str, sailor_id: str, action: str, by: str = 'admin', reason: str = '', ip: str = '',
            ua: str = '', sail_number: str = '') -> dict:
        """A correction by staff on a session's board: any state (on needs the sail number)."""
        now = time.time()
        reason = clean_text(reason, REASON_MAX, 'reason')
        sail_number = clean_text(sail_number, SAIL_MAX, 'sail number')
        if by != 'admin':
            raise SignonError("bad actor", 500)
        with self.tx() as c:
            s = self._session(c, sid)
            if not c.execute("SELECT 1 FROM roster WHERE sid=? AND sailor_id=?", (sid, sailor_id)).fetchone():
                raise SignonError("Not on this session's list", 404)
            if s['archived']:
                raise SignonError("This sign-on session has finished", 409)
            if action not in STATES:
                raise SignonError("action must be one of " + ', '.join(STATES))
            if action == 'on' and not fold_sail(sail_number):
                raise SignonError("Enter the sail number they are on")
            last = self._states(c, sid).get(sailor_id)
            cur = last['new_state'] if last else 'none'
            late = int(action in ('off', 'ashore') and cur not in ('off', 'ashore') and now > s['due'])
            return self._result(c, self._insert_action(c, sid, sailor_id, action, cur, action, now, None, 'admin',
                                                       reason, late, '', '', ip, ua, sail_number))

    def register(self, d: dict, confirm_new: bool = False, allow_new=None, kiosk_id: str | None = None) -> dict:
        """A sailor not on the list adds themselves (name, sail number and mobile;
        emergency contact optional) into the list SELF_LIST, which the admin can
        switch off to stop this, then on the sign-on session's list. Someone of the same name on it is
        offered back first (409 with 'existing') unless confirm_new. Sending the
        same details again returns the same sailor (taking its emergency contact).
        allow_new(), if given, is asked just before a new sailor is added (under
        the store lock): False refuses it (a rate limit); its undo(), if any, is
        called when adding then fails."""
        name = clean_text(d.get('name'), NAME_MAX, 'name', required=True)
        sail = clean_text(d.get('sail_number'), SAIL_MAX, 'sail number', required=True)
        phone = clean_phone(d.get('phone'), 'mobile')
        if len(re.sub(r'\D', '', phone)) < 8:
            raise SignonError("Enter your mobile number")
        ename = clean_text(d.get('emergency_name'), NAME_MAX, 'emergency contact')
        ephone = clean_phone(d.get('emergency_phone'), 'emergency phone')
        if len(fold(name)) < 3 or not fold_sail(sail):
            raise SignonError("Enter your full name and sail number")
        with self.tx() as c:
            # a kiosk revoked since its request was checked can't add anyone (same transaction)
            if kiosk_id and not c.execute("SELECT 1 FROM kiosks WHERE id=? AND revoked IS NULL", (kiosk_id,)).fetchone():
                raise SignonError("This kiosk link is not valid (revoked?)", 403)
            now = time.time()
            live, _, _ = self._page_state(c, now)
            if not live:
                raise SignonError("No sign-on session open now", 409)
            sid = live['sid']
            if not live['opens'] <= now < live['closes']:
                raise SignonError(f"Sign-on closed at {live['closes_local']}, see the race office", 409)
            lst = c.execute("SELECT * FROM lists WHERE source='self'").fetchone()
            if lst and not lst['enabled']:
                raise SignonError("New sailors can't be added here, see the race office", 403)
            if lst:
                for o in c.execute("SELECT * FROM sailors WHERE list_id=? AND status='active'", (lst['id'],)):
                    if fold(o['name']) == fold(name) and fold_sail(o['sail_number']) == fold_sail(sail) and \
                            re.sub(r'\D', '', o['phone']) == re.sub(r'\D', '', phone):
                        # sent again (maybe with the emergency contact corrected)
                        if (ename, ephone) != (o['emergency_name'], o['emergency_phone']):
                            c.execute("UPDATE sailors SET emergency_name=?, emergency_phone=?, updated=? WHERE id=?",
                                      (ename, ephone, time.time(), o['id']))
                            self._bump(c)
                        return {'sailor': self._entry(c, sid, o['id']), 'repeated': True}
                if c.execute("SELECT COUNT(*) FROM sailors WHERE list_id=?", (lst['id'],)).fetchone()[0] >= SELF_MAX:
                    raise SignonError("Too many new sailors, see the race office", 409)
            if not confirm_new:
                same = [dict(r) for r in c.execute("SELECT sailor_id AS id, name, sail_number FROM roster WHERE sid=?",
                                                   (sid,)) if fold(r['name']) == fold(name)]
                if same:
                    raise SignonError(f"{name} is already on the list", 409, {'existing': same})
            if not lst:
                label = SELF_LIST
                if c.execute("SELECT 1 FROM lists WHERE name=? COLLATE NOCASE", (label,)).fetchone():
                    label = f"{SELF_LIST} (new sailors)"
                lid = self._new_list(c, label)
                c.execute("UPDATE lists SET source='self' WHERE id=?", (lid,))
            else:
                lid = lst['id']
            if allow_new and not allow_new():
                raise SignonError("Too many new sailors from here, see the race office", 429)
            try:
                return self._add_self(c, sid, lid, name, sail, phone, ename, ephone, apart=confirm_new)
            except BaseException:
                if allow_new and hasattr(allow_new, 'undo'):
                    allow_new.undo()
                raise

    def _add_self(self, c, sid, lid, name, sail, phone, ename, ephone, apart=False) -> dict:
        new = new_id()
        c.execute("INSERT INTO sailors(id, name, sail_number, phone, emergency_name, emergency_phone, sails, "
                  "status, updated, list_id, apart) VALUES(?,?,?,?,?,?,?,'active',?,?,?)",
                  (new, name, sail, phone, ename, ephone, json.dumps([sail]), time.time(), lid, int(bool(apart))))
        self._rebuild_rosters(c)
        self._bump(c)
        return {'sailor': self._entry(c, sid, new), 'repeated': False}

    def _entry(self, c, sid: str, sailor_id: str) -> dict:
        """The session's list entry for a sailor: theirs, or the same person's from
        another list."""
        r = c.execute("SELECT r.sailor_id AS id, r.name, r.sail_number, s.sails FROM roster r LEFT JOIN sailors s "
                      "ON s.id = r.sailor_id WHERE r.sid=? AND r.sailor_id=?", (sid, sailor_id)).fetchone()
        if not r:
            me = dict(c.execute("SELECT * FROM sailors WHERE id=?", (sailor_id,)).fetchone())
            for o in c.execute("SELECT r.sailor_id AS id, r.name, r.sail_number, s.sails, s.member_id, s.list_id, s.apart, s.phone "
                               "FROM roster r LEFT JOIN sailors s ON s.id = r.sailor_id WHERE r.sid=?", (sid,)):
                if same_person(me, dict(o)):
                    r = o
                    break
        if not r:
            raise SignonError("Added, but not on this session's list, see the race office", 409)
        return {'id': r['id'], 'name': r['name'], 'sail_number': r['sail_number'], 'sails': load_sails(r['sails'])}

    @staticmethod
    def _result(c, a, repeated: bool = False) -> dict:
        return {'state': a['new_state'], 'ts': a['ts'], 'receipt': a['action_id'][-6:].upper(),
                'late': bool(a['late']), 'repeated': repeated, 'sail_number': a['sail_number']}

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
            # contact details missing from a sailor's entry, from the same person in another list
            if any(not (r['phone'] and r['emergency_name'] and r['emergency_phone']) for r in rows):
                others = {}
                for o in c.execute("SELECT * FROM sailors WHERE status != 'deleted'"):
                    others.setdefault(fold(o['name']), []).append(dict(o))
                members = {fold_sail(o['member_id']): o for os_ in others.values() for o in os_ if o['member_id']}
                for r in rows:
                    if r['phone'] and r['emergency_name'] and r['emergency_phone']:
                        continue
                    me = c.execute("SELECT * FROM sailors WHERE id=?", (r['id'],)).fetchone()
                    if not me:
                        continue
                    me = dict(me)
                    m = fold_sail(me['member_id'])
                    cands = others.get(fold(me['name']), []) + ([members[m]] if m and m in members else [])
                    for o in cands:
                        if o['id'] != me['id'] and same_person(me, o):
                            for k in ('phone', 'emergency_name', 'emergency_phone'):
                                if not r[k] and o[k]:
                                    r[k] = o[k]
            # the sail each sailor signed on with (their latest sign-on in this session)
            used = {r['sailor_id']: r['sail_number'] for r in c.execute(
                "SELECT a.sailor_id, a.sail_number FROM actions a JOIN (SELECT sailor_id, MAX(seq) seq FROM actions "
                "WHERE sid=? AND new_state='on' AND sail_number!='' GROUP BY sailor_id) m ON a.seq = m.seq", (sid,))}
            for r in rows:
                r['list_sail'] = r['sail_number']
                r['sail_number'] = used.get(r['id']) or r['sail_number']
            flags = {r['sailor_id']: r['f'] for r in c.execute(
                "SELECT sailor_id, GROUP_CONCAT(DISTINCT flag) f FROM actions WHERE sid=? AND flag!='' "
                "GROUP BY sailor_id", (sid,))}
            for r in rows:
                r['flags'] = sorted(set((flags.get(r['id']) or '').replace(',', ' ').split()))
            return {'session': self._public_session(s, now) | {'code': s['code'], 'archived': s['archived'],
                                                               'archive_reason': s['archive_reason']},
                    'counts': self._counts(c, sid), 'sailors': rows, 'now': now}

    def finish_list(self) -> dict:
        """The Finish Recorder's sailors: who signed on in the sign-on session (still out or
        signed off since), with the sail they signed on with."""
        now = time.time()
        with self.tx() as c:
            cur = self._signon_session(c, now)
            if cur is None:
                return {'session': None, 'sailors': []}
            sid = cur['sid']
            st = self._states(c, sid)
            out = {r['sailor_id']: r['sail_number'] for r in c.execute(
                "SELECT a.sailor_id, a.sail_number FROM actions a JOIN (SELECT sailor_id, MAX(seq) seq FROM actions "
                "WHERE sid=? AND new_state='on' GROUP BY sailor_id) m ON a.seq = m.seq", (sid,))}
            rows = []
            for r in c.execute("SELECT sailor_id, name, sail_number FROM roster WHERE sid=? "
                               "ORDER BY name COLLATE NOCASE", (sid,)):
                a = st.get(r['sailor_id'])
                if r['sailor_id'] not in out or not a or a['new_state'] not in ('on', 'off'):
                    continue
                rows.append({'id': r['sailor_id'], 'name': r['name'],
                             'sail_number': out[r['sailor_id']] or r['sail_number'], 'state': a['new_state']})
            return {'session': self._public_session(cur, now), 'sailors': rows}

    def actions(self, sid: str) -> list[dict]:
        with self.tx() as c:
            self._session(c, sid)
            return [dict(r) for r in c.execute(
                "SELECT a.*, r.name, r.sail_number AS list_sail, k.name AS kiosk FROM actions a LEFT JOIN roster r "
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
            if r['state'] not in ('on', 'off', 'ashore'):
                continue        # only who signed on or off (not everyone on the lists)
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
