#!/usr/bin/env python3
"""
Windsurfer Tracker - Multi-Event UDP Server with HTTP Admin API
Receives position reports from sailor apps, sends ACKs, logs data.
Provides HTTP endpoints for admin functions, course management, and event management.
Supports multiple concurrent events, each with its own data directory and passwords.
"""

import selectors
import socket
import json
import struct
import time
import math
import argparse
import os
import re
import sys
import threading
import copy
import shutil
import traceback
import email.utils
from datetime import datetime, date, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, urlencode
import urllib.request
import urllib.error

# Force line-buffered output for real-time logging with tail -f
sys.stdout.reconfigure(line_buffering=True)


def format_timestamp(ts: int) -> str:
    """Convert unix timestamp to readable format."""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def format_position(lat: float, lon: float) -> str:
    """Format lat/lon for display."""
    lat_dir = "S" if lat < 0 else "N"
    lon_dir = "W" if lon < 0 else "E"
    return f"{abs(lat):.5f}°{lat_dir} {abs(lon):.5f}°{lon_dir}"


def log(msg: str) -> None:
    """Print a message with local timestamp prefix."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} {msg}")


# Routine per-request [HTTP] and per-cycle [COMPRESS] status lines are high-volume and
# drown out the useful log; silenced by default. Enable with --log-http / --log-compress.
# (Auth-failure [HTTP] and [COMPRESS] error messages are always logged, regardless.)
LOG_HTTP = False
LOG_COMPRESS = False


def _schedule_server_restart(delay: float = 0.7) -> None:
    """Re-exec this process after a short delay (so the HTTP restart response flushes
    to the client first). os.execv keeps the same PID — clean under systemd — and
    reloads all code + config; on-disk state (positions, gt06_state, etc.) is restored
    on startup. All listeners set SO_REUSEADDR and sockets are close-on-exec, so the
    ports rebind cleanly."""
    def _do_restart() -> None:
        log("[MANAGE] re-execing server now (os.execv)")
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        try:
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:
            # Fall back to a hard exit so systemd's Restart= brings us back.
            log(f"[MANAGE] execv failed ({e}); exiting for systemd restart")
            os._exit(1)
    threading.Timer(delay, _do_restart).start()


def rotate_file(filepath: Path) -> Path | None:
    """Rotate a file to FILENAME.1, FILENAME.2, etc. Returns new path or None if file doesn't exist."""
    if not filepath.exists():
        return None

    # Find the next available number
    n = 1
    while True:
        new_path = filepath.parent / f"{filepath.name}.{n}"
        if not new_path.exists():
            break
        n += 1

    filepath.rename(new_path)
    log(f"Rotated {filepath} -> {new_path}")
    return new_path


DELETED_COURSES_KEEP = 200   # newest deleted named courses kept in the recycle bin
COURSE_HISTORY_MAX = 500     # newest live-course versions listed by course-history


def load_json_file(path: Path, default):
    """Parsed JSON from path, or default if it doesn't exist."""
    if not path.exists():
        return default
    with open(path, 'r') as f:
        return json.load(f)


def save_json_atomic(path: Path, obj, mode: int = 0o644) -> None:
    """Write JSON via a uniquely named temp file and rename. mode: the file's
    permissions (mkstemp makes 0600; course files are served by the web server)."""
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, indent=2)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# One lock per event round every read-modify-write of its course files
# (courses.json, the recycle bin, course.json rotation), so concurrent admin
# requests can't overwrite each other's changes.
_course_locks: dict[int, threading.Lock] = {}
_course_locks_guard = threading.Lock()


def course_lock(eid: int) -> threading.Lock:
    with _course_locks_guard:
        return _course_locks.setdefault(eid, threading.Lock())


# One lock per day summary file, round admin edits (sublogs, hidden, sublog
# course) and the summary generator's merge-and-write, so neither loses the other's change.
_summary_locks: dict[str, threading.Lock] = {}
_summary_locks_guard = threading.Lock()


def summary_lock(path: Path) -> threading.Lock:
    with _summary_locks_guard:
        return _summary_locks.setdefault(str(path.resolve()), threading.Lock())


LOG_FILE_RE = re.compile(r'^(\d{4}_\d{2}_\d{2})\.jsonl(\.\d+)?$')

# Limits for a course stored with a sub-log (marks as laid for that race)
SUBLOG_COURSE_MAX_BYTES = 256 * 1024
SUBLOG_COURSE_MAX_COURSES = 6
SUBLOG_COURSE_MAX_MARKS = 100
SUBLOG_COURSE_MAX_DEPTH = 8


def validate_course(course) -> str | None:
    """Sanity-check a course object (as course.json holds). Returns an error or None."""
    if not isinstance(course, dict):
        return "course must be an object"
    if len(json.dumps(course)) > SUBLOG_COURSE_MAX_BYTES:
        return "course too large"

    # json.loads accepts NaN/Infinity, which would make the summary invalid JSON
    def walk(v, depth):
        if depth > SUBLOG_COURSE_MAX_DEPTH:
            return "course nested too deeply"
        if isinstance(v, float) and not math.isfinite(v):
            return "course contains a non-finite number"
        children = v.values() if isinstance(v, dict) else v if isinstance(v, list) else ()
        for c in children:
            err = walk(c, depth + 1)
            if err:
                return err
        return None
    err = walk(course, 0)
    if err:
        return err

    def point_err(p, what):
        if not isinstance(p, dict):
            return f"{what} must be an object"
        lat, lon = p.get('lat'), p.get('lon')
        if (not isinstance(lat, (int, float)) or isinstance(lat, bool) or
                not isinstance(lon, (int, float)) or isinstance(lon, bool)):
            return f"{what} needs numeric lat and lon"
        if not (-90 <= lat <= 90 and -540 <= lon <= 540):
            return f"{what} position out of range"
        return None

    extra = course.get('extraCourses', [])
    if not isinstance(extra, list):
        return "extraCourses must be a list"
    subs = [course] + extra
    if len(subs) > SUBLOG_COURSE_MAX_COURSES:
        return "too many courses"
    for i, c in enumerate(subs):
        if not isinstance(c, dict):
            return "each course must be an object"
        letter = chr(65 + i)
        for key in ('start', 'finish'):
            if c.get(key) is not None:
                err = point_err(c[key], f"course {letter} {key}")
                if err:
                    return err
        marks = c.get('marks', [])
        if not isinstance(marks, list):
            return f"course {letter} marks must be a list"
        if len(marks) > SUBLOG_COURSE_MAX_MARKS:
            return f"course {letter} has too many marks"
        for n, m in enumerate(marks, 1):
            err = point_err(m, f"course {letter} mark {n}")
            if err:
                return err
    return None


def private_event_dir(data_dir: Path, eid: int) -> Path:
    """An event's private files: outside the public web tree, <static>/../private/<eid>/
    (resolved first, so a relative static dir such as "." still lands outside it)."""
    return data_dir.resolve().parent.parent / "private" / str(eid)


def private_bin_path(data_dir: Path, eid: int) -> Path:
    """Recycle bin for an event, in its private dir."""
    return private_event_dir(data_dir, eid) / "deleted_courses.json"


# registration data (contact details), and any copy or temp file of it
REGISTRATION_FILE_RE = re.compile(r'^registrations.*\.(jsonl|tmp)', re.IGNORECASE)


def _private_dir(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def registrations_file(tracker, name: str = 'registrations.jsonl') -> Path:
    """A registrations file (contact details) for the tracker's event, in its private dir."""
    return _private_dir(private_event_dir(tracker.data_dir, tracker.eid)) / name


def migrate_public_registrations(data_dir: Path, eid: int) -> list[str]:
    """Move registration files left in an event's (public) data dir by an earlier
    version into its private dir. Each is first made unreadable to other users, then
    copied to a new private file and only then removed; one that clashes with an
    existing private file is kept beside it as <name>.legacy-<unique>. Returns the
    names still left in the public dir (after logging why)."""
    import tempfile
    try:
        names = sorted(f.name for f in data_dir.iterdir() if f.is_file() and REGISTRATION_FILE_RE.match(f.name))
    except FileNotFoundError:
        return []
    left = []
    for name in names:
        src = data_dir / name
        try:
            os.chmod(src, 0o600)
            priv = _private_dir(private_event_dir(data_dir, eid))
            fd, tmp = tempfile.mkstemp(dir=str(priv), prefix=f".{name}.")
            try:
                with os.fdopen(fd, 'wb') as f, open(src, 'rb') as inp:
                    shutil.copyfileobj(inp, f)
                    f.flush()
                    os.fsync(f.fileno())
                dst = priv / name
                if dst.exists():
                    fd2, legacy = tempfile.mkstemp(dir=str(priv), prefix=f"{name}.legacy-")
                    os.close(fd2)
                    dst = Path(legacy)
                os.replace(tmp, dst)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            src.unlink()
            log(f"[EVENT {eid}] Moved {name} out of the public data dir to private/{eid}/{dst.name}")
        except Exception as e:
            left.append(name)
            log(f"[EVENT {eid}] ERROR: {name} is still in the public data dir {data_dir}: {e}")
    return left


def normalize_bin(entries) -> tuple[list[dict], bool]:
    """Recycle-bin entries cleaned up: only well-formed ones, exact duplicates dropped,
    and every entry given a valid id unique within the bin. Returns (entries, changed)."""
    import uuid
    out, seen_content, seen_ids, changed = [], set(), set(), False
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict) or not isinstance(e.get('course'), dict):
            changed = True
            continue
        content = json.dumps({k: v for k, v in e.items() if k != 'id'}, sort_keys=True)
        if content in seen_content:
            changed = True
            continue
        seen_content.add(content)
        if not isinstance(e.get('deleted'), (int, float)):
            e['deleted'] = 0
            changed = True
        eid_ = e.get('id')
        if not isinstance(eid_, str) or not re.fullmatch(r'[0-9a-f]{32}', eid_) or eid_ in seen_ids:
            e['id'] = uuid.uuid4().hex
            changed = True
        seen_ids.add(e['id'])
        out.append(e)
    return out, changed


def migrate_public_bin_files(data_dir: Path, bin_file: Path, eid: int) -> None:
    """Move a recycle bin left in the event's (public) data dir by an earlier version
    into the private bin, merging with any private one (nothing dropped). A file that
    can't be read is moved into the private dir as deleted_courses.json.bad-<time>,
    so it is no longer public but still kept. Call with course_lock held."""
    old = data_dir / "deleted_courses.json"
    if not old.exists():
        return
    bin_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        legacy = load_json_file(old, [])
        current = load_json_file(bin_file, [])
        if not isinstance(legacy, list) or not isinstance(current, list):
            raise ValueError("recycle bin is not a list")
    except Exception as e:
        import tempfile
        fd, bad = tempfile.mkstemp(dir=str(bin_file.parent), prefix=f"{bin_file.name}.bad-{int(time.time())}-")
        with os.fdopen(fd, 'wb') as f, open(old, 'rb') as src:   # 0600 from creation, never overwrites
            shutil.copyfileobj(src, f)
        bad = Path(bad)
        old.unlink()
        log(f"[EVENT {eid}] Unreadable recycle bin moved out of the public data dir to {bad.name}: {e}")
        return
    merged, _ = normalize_bin(current + legacy)
    merged.sort(key=lambda x: x.get('deleted', 0))
    save_json_atomic(bin_file, merged, mode=0o600)
    old.unlink()
    log(f"[EVENT {eid}] Recycle bin moved out of the public data dir ({len(legacy)} entries)")


def migrate_public_bin(tracker) -> None:
    migrate_public_bin_files(tracker.data_dir, tracker.deleted_courses_file, tracker.eid)


def load_deleted_courses(tracker) -> list[dict]:
    """The event's recycle bin, newest last; entries {id, name, deleted, course}.
    Kept outside the public web tree. Clean-ups are saved without trimming, so
    reading never drops entries. Call with course_lock held."""
    migrate_public_bin(tracker)
    deleted, changed = normalize_bin(load_json_file(tracker.deleted_courses_file, []))
    if changed:
        save_deleted_courses(tracker, deleted, keep_all=True)
    return deleted


def save_deleted_courses(tracker, deleted: list[dict], keep_all: bool = False) -> None:
    """Save the bin (newest DELETED_COURSES_KEEP entries unless keep_all)."""
    tracker.deleted_courses_file.parent.mkdir(parents=True, exist_ok=True)
    deleted.sort(key=lambda e: e.get('deleted', 0))
    save_json_atomic(tracker.deleted_courses_file, deleted if keep_all else deleted[-DELETED_COURSES_KEEP:], mode=0o600)


def bin_course(tracker, name: str, course: dict) -> None:
    """Add a named course to the recycle bin. Call with course_lock held."""
    import uuid
    deleted = load_deleted_courses(tracker)
    deleted.append({"id": uuid.uuid4().hex, "name": name, "deleted": time.time(), "course": course})
    save_deleted_courses(tracker, deleted)


def course_history(event_dir: Path) -> list[dict]:
    """Live course versions: course.json and its rotations course.json.N, newest
    first, as {file, time, course}. Saving a course in the course editor also saves
    the live course, so this holds earlier versions of courses edited there,
    including deleted ones. Only the newest COURSE_HISTORY_MAX files are read."""
    files = []
    for p in [event_dir / "course.json"] + list(event_dir.glob("course.json.[0-9]*")):
        if p.name != "course.json" and not p.name[len("course.json."):].isdigit():
            continue
        try:
            files.append((p.stat().st_mtime, p))
        except OSError:
            continue
    files.sort(key=lambda x: x[0], reverse=True)
    out = []
    for mtime, p in files[:COURSE_HISTORY_MAX]:
        try:
            with open(p, 'r') as f:
                course = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(course, dict) or not course.get('start'):
            continue
        ts = course.get('updated')
        out.append({"file": p.name, "time": ts if isinstance(ts, (int, float)) else mtime, "course": course})
    out.sort(key=lambda e: e["time"], reverse=True)
    return out


def _unique_archive_path(parent: Path, base_name: str, date_str: str) -> Path:
    """Return parent/old_logs/<base>.<date>[.<N>] picking the first non-existing N."""
    old_dir = parent / "old_logs"
    old_dir.mkdir(exist_ok=True)
    candidate = old_dir / f"{base_name}.{date_str}"
    if not candidate.exists():
        return candidate
    n = 1
    while True:
        candidate = old_dir / f"{base_name}.{date_str}.{n}"
        if not candidate.exists():
            return candidate
        n += 1


def rotate_copytruncate(path: Path, archive_path: Path) -> bool:
    """Copy `path` to `archive_path` and truncate the original in place.

    Used for log files we don't own the fd for (e.g. tracker.log, redirected
    from systemd stdout). Because systemd opened the file in append mode, new
    writes after truncation start at offset 0. A tiny window between copy and
    truncate may drop a write, which is acceptable for a daily rotator.
    """
    import shutil
    if not path.exists():
        return False
    try:
        # open for write first: if we can't truncate, fail before copying
        with open(path, "r+b") as f:
            shutil.copy2(path, archive_path)
            f.truncate(0)
        return True
    except Exception as e:
        log(f"[ROTATE] copytruncate failed for {path}: {e}")
        # don't leave a partial/cumulative archive behind (archive_path is
        # always a fresh name from _unique_archive_path)
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False


class LogRotator:
    """Daily log rotation at server-local midnight.

    Each registered handler is a callable(date_str) that performs one
    rotation. date_str is the YYYY-MM-DD label for the day that just ended.
    Runs in a daemon thread.
    """

    def __init__(self):
        self._handlers: list = []
        self._stop = threading.Event()

    def register(self, handler):
        """Register a rotation handler — callable(date_str) -> None."""
        self._handlers.append(handler)

    def stop(self):
        self._stop.set()

    def _seconds_until_next_midnight(self) -> float:
        from datetime import timedelta
        now = datetime.now()
        tomorrow = (now + timedelta(days=1)).date()
        next_midnight = datetime.combine(tomorrow, datetime.min.time())
        return max(1.0, (next_midnight - now).total_seconds())

    def run(self):
        from datetime import timedelta
        log("[ROTATE] Daily log rotator started")
        while not self._stop.is_set():
            sleep_s = self._seconds_until_next_midnight()
            if self._stop.wait(sleep_s):
                return
            # Label the rotated logs with yesterday's date (the day that just ended)
            date_str = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d")
            for handler in self._handlers:
                try:
                    handler(date_str)
                except Exception as e:
                    log(f"[ROTATE] Handler error: {e}")


def sanitize_tracker_packet(packet: dict) -> dict:
    """Sanitize tracker packet inputs to prevent HTML injection and ensure type safety.

    - String fields: Strip HTML tags, limit length
    - Numeric fields: Ensure they are numbers, use defaults if invalid
    - Boolean fields: Ensure they are booleans
    """
    # HTML tag pattern for stripping
    html_tag_pattern = re.compile(r'<[^>]+>')

    def sanitize_string(value, max_length: int = 64, default: str = "?") -> str:
        """Sanitize a string value: strip HTML, limit length."""
        if not isinstance(value, str):
            value = str(value) if value is not None else default
        # Strip HTML tags
        value = html_tag_pattern.sub('', value)
        # Strip dangerous characters
        value = value.replace('<', '').replace('>', '').replace('&', '').replace('"', '').replace("'", '')
        # Limit length
        return value[:max_length].strip() or default

    def sanitize_int(value, default: int = 0, min_val: int = None, max_val: int = None) -> int:
        """Sanitize an integer value."""
        try:
            result = int(value) if value is not None else default
            if min_val is not None:
                result = max(min_val, result)
            if max_val is not None:
                result = min(max_val, result)
            return result
        except (ValueError, TypeError):
            return default

    def sanitize_float(value, default: float = 0.0, min_val: float = None, max_val: float = None) -> float:
        """Sanitize a float value."""
        try:
            result = float(value) if value is not None else default
            if min_val is not None:
                result = max(min_val, result)
            if max_val is not None:
                result = min(max_val, result)
            return result
        except (ValueError, TypeError):
            return default

    def sanitize_bool(value, default: bool = False) -> bool:
        """Sanitize a boolean value."""
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.lower() in ('true', '1', 'yes')
        try:
            return bool(value)
        except (ValueError, TypeError):
            return default

    # Sanitize the packet in place
    sanitized = {}

    # String fields
    sanitized['id'] = sanitize_string(packet.get('id'), max_length=32, default='???')
    sanitized['role'] = sanitize_string(packet.get('role'), max_length=16, default='sailor')
    sanitized['ver'] = sanitize_string(packet.get('ver'), max_length=64, default='?')
    if 'os' in packet:
        sanitized['os'] = sanitize_string(packet.get('os'), max_length=64, default='')
    if 'pwd' in packet:
        sanitized['pwd'] = sanitize_string(packet.get('pwd'), max_length=64, default='')

    # Integer fields
    sanitized['sq'] = sanitize_int(packet.get('sq'), default=0, min_val=0)
    sanitized['ts'] = sanitize_int(packet.get('ts'), default=0, min_val=0)
    sanitized['hdg'] = sanitize_int(packet.get('hdg'), default=0, min_val=0, max_val=360)
    sanitized['bat'] = sanitize_int(packet.get('bat'), default=-1, min_val=-1, max_val=100)
    sanitized['sig'] = sanitize_int(packet.get('sig'), default=-1, min_val=-1, max_val=4)
    sanitized['eid'] = sanitize_int(packet.get('eid'), default=1, min_val=1)
    if 'hr' in packet and packet.get('hr') is not None:
        sanitized['hr'] = sanitize_int(packet.get('hr'), default=0, min_val=0, max_val=300)

    # Float fields
    sanitized['lat'] = sanitize_float(packet.get('lat'), default=0.0, min_val=-90.0, max_val=90.0)
    sanitized['lon'] = sanitize_float(packet.get('lon'), default=0.0, min_val=-180.0, max_val=180.0)
    sanitized['spd'] = sanitize_float(packet.get('spd'), default=0.0, min_val=0.0, max_val=100.0)
    if 'bdr' in packet and packet.get('bdr') is not None:
        sanitized['bdr'] = sanitize_float(packet.get('bdr'), default=0.0, min_val=0.0, max_val=100.0)
    if 'hac' in packet and packet.get('hac') is not None:
        sanitized['hac'] = sanitize_float(packet.get('hac'), default=0.0, min_val=0.0, max_val=10000.0)
    if 'nsats' in packet and packet.get('nsats') is not None:
        sanitized['nsats'] = sanitize_int(packet.get('nsats'), default=0, min_val=0, max_val=200)

    # Device ID (stable identifier, optional)
    if 'did' in packet:
        sanitized['did'] = sanitize_string(packet.get('did'), max_length=64, default='')

    # Boolean fields
    sanitized['ast'] = sanitize_bool(packet.get('ast'), default=False)
    if 'chg' in packet:
        sanitized['chg'] = sanitize_bool(packet.get('chg'), default=False)
    if 'ps' in packet:
        sanitized['ps'] = sanitize_bool(packet.get('ps'), default=False)
    if 'stopped' in packet:
        sanitized['stopped'] = sanitize_bool(packet.get('stopped'), default=False)
    if 'idle' in packet:
        sanitized['idle'] = sanitize_bool(packet.get('idle'), default=False)

    # Pass through pos array (1Hz mode) with sanitized values
    # Format: [[ts, lat, lon], ...] or [[ts, lat, lon, spd], ...]
    if 'pos' in packet and isinstance(packet.get('pos'), list):
        sanitized_pos = []
        for pos in packet['pos'][:100]:  # Limit to 100 positions
            if isinstance(pos, list) and len(pos) >= 3:
                entry = [
                    sanitize_int(pos[0], default=0, min_val=0),  # timestamp
                    sanitize_float(pos[1], default=0.0, min_val=-90.0, max_val=90.0),  # lat
                    sanitize_float(pos[2], default=0.0, min_val=-180.0, max_val=180.0)  # lon
                ]
                # Include speed if present (4th element)
                if len(pos) >= 4:
                    entry.append(sanitize_float(pos[3], default=0.0, min_val=0.0, max_val=100.0))  # spd in knots
                sanitized_pos.append(entry)
        if sanitized_pos:
            sanitized['pos'] = sanitized_pos

    # Pass through flags dict if present
    if 'flg' in packet and isinstance(packet.get('flg'), dict):
        sanitized['flg'] = packet['flg']

    return sanitized


def get_course_timestamp(course_path: Path) -> float | None:
    """Get the 'updated' timestamp from inside a course file.

    Returns the internal 'updated' field if present, otherwise file mtime.
    """
    try:
        with open(course_path, 'r') as f:
            course = json.load(f)
            if 'updated' in course:
                return course['updated']
            # Fallback to file mtime
            return course_path.stat().st_mtime
    except Exception:
        return None


def find_applicable_course(event_dir: Path, log_end_ts: float) -> tuple[str, float] | None:
    """Find the course file that was active at log_end_ts.

    Scans course.json and rotated versions (course.json.1, course.json.2, etc.)
    and returns the one with the latest 'updated' timestamp that is <= log_end_ts.

    Returns (course_filename, updated_ts) or None if no applicable course.
    """
    course_files = []

    # Check main course.json
    base = event_dir / "course.json"
    if base.exists():
        ts = get_course_timestamp(base)
        if ts is not None:
            course_files.append((base.name, ts))

    # Check rotated versions (course.json.1, course.json.2, ...)
    # Use glob to find all rotated files without arbitrary limit
    for rotated in event_dir.glob("course.json.[0-9]*"):
        # Verify the suffix is purely numeric (avoid matching course.json.backup etc)
        suffix = rotated.name[12:]  # len("course.json.") == 12
        if suffix.isdigit():
            ts = get_course_timestamp(rotated)
            if ts is not None:
                course_files.append((rotated.name, ts))

    if not course_files:
        return None

    # Find latest course that was created before log ended
    applicable = [(f, t) for f, t in course_files if t <= log_end_ts]
    if applicable:
        return max(applicable, key=lambda x: x[1])

    # No course was active at the time of this log
    return None


SUMMARY_EDIT_KEYS = ('sublogs', 'hidden')   # admin-set log entry fields kept on regeneration


def preserve_summary_edits(summary_file: Path, logs_data: list) -> None:
    """Copy admin-set fields (sublogs, hidden) from the existing summary into
    freshly generated log entries. Entries match by start_ts first (a log rotated
    to .N keeps its start), else by file name. Call with summary_lock held."""
    try:
        old_summary = load_json_file(summary_file, {})
    except Exception:
        return  # unreadable old summary: continue without its edits
    old_logs = [o for o in old_summary.get('logs', []) or []
                if isinstance(o, dict) and any(k in o for k in SUMMARY_EDIT_KEYS)]
    if not old_logs:
        return
    new_starts = {e.get('start_ts') for e in logs_data}
    used = set()
    for entry in logs_data:
        match = next((i for i, o in enumerate(old_logs)
                      if i not in used and o.get('start_ts') == entry.get('start_ts')), None)
        if match is None:
            match = next((i for i, o in enumerate(old_logs)
                          if i not in used and o.get('file') == entry.get('file')
                          and o.get('start_ts') not in new_starts), None)
        if match is None:
            continue
        used.add(match)
        for k in SUMMARY_EDIT_KEYS:
            if k in old_logs[match]:
                entry[k] = old_logs[match][k]


def logs_signature(log_files) -> list:
    """[[name, size, mtime_ns], ...] of a day's log files: what a summary was built from.
    Stored in the summary, so admin edits (which rewrite the summary file) can't make a
    stale summary look current, and any change to the logs forces regeneration."""
    sig = []
    for f in sorted(log_files, key=lambda p: p.name):
        try:
            st = f.stat()
        except OSError:
            continue
        sig.append([f.name, st.st_size, st.st_mtime_ns])
    return sig


def generate_log_summaries(log_dir: Path) -> int:
    """
    Generate summary JSON files for each day's logs.

    Scans the log directory for YYYY_MM_DD.jsonl files (and rotations),
    and generates YYYY_MM_DD_summary.json with metadata about each log segment.

    Uses file modification times to skip regeneration if logs haven't changed.

    Returns the number of summaries generated/updated.
    """
    import re
    from collections import defaultdict

    if not log_dir.exists():
        return 0

    # Find all log files grouped by date
    # Pattern: YYYY_MM_DD.jsonl or YYYY_MM_DD.jsonl.N
    date_pattern = re.compile(r'^(\d{4}_\d{2}_\d{2})\.jsonl(\.(\d+))?$')

    # Group files by date
    date_files: dict[str, list[Path]] = defaultdict(list)
    for f in log_dir.iterdir():
        match = date_pattern.match(f.name)
        if match:
            date_str = match.group(1)
            date_files[date_str].append(f)

    updated_count = 0

    for date_str, log_files in date_files.items():
        summary_file = log_dir / f"{date_str}_summary.json"

        # Regenerate when the logs differ from what the summary was built from. Summaries
        # from before logs_sig existed fall back to comparing modification times.
        sig = logs_signature(log_files)
        if summary_file.exists():
            try:
                old_sig = load_json_file(summary_file, {}).get('logs_sig')
            except Exception:
                old_sig = None
            if old_sig is not None:
                if old_sig == sig:
                    continue
            else:
                summary_mtime = summary_file.stat().st_mtime
                log_mtimes = [f.stat().st_mtime for f in log_files]
                if summary_mtime >= (max(log_mtimes) if log_mtimes else 0):
                    continue

        # Generate summary for this date
        logs_data = []
        # Day-level last-seen display name per tracker, persisted across the day's
        # rotation files, so a record that transiently lacks displayid folds into
        # the tracker's current name instead of spawning a separate G-id entry.
        last_displayid: dict[str, str] = {}

        # Process oldest rotation first (highest .N), the live base file (.0) last,
        # so last_displayid forward-fills chronologically — a name assigned later
        # must not fill earlier-file null records. (clear_today rotates the old
        # file to .1 and writes new points to the base, so filename order alone is
        # not chronological.)
        def _rotation_idx(f):
            m = date_pattern.match(f.name)
            return int(m.group(3)) if m and m.group(3) else 0

        for log_file in sorted(log_files, key=_rotation_idx, reverse=True):
            # Parse rotation index from filename
            match = date_pattern.match(log_file.name)
            rotation_idx = int(match.group(3)) if match.group(3) else 0

            # Scan the log file
            start_ts = None
            end_ts = None
            point_count = 0
            sailors: dict[str, dict] = {}  # key -> {points, first_ts, last_ts, id, displayid}
            # Key on the display name (displayid) so a tracker reassigned from one
            # sailor to another mid-day shows as TWO entries (track review can pick
            # each separately). A record that transiently lacks displayid is keyed
            # by the tracker's last-seen name (forward-fill via last_displayid), so
            # it folds into the current name instead of creating a spurious G-id
            # entry — only a never-yet-named tracker keys by sailor_id.

            try:
                with open(log_file, 'r') as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                            ts = entry.get('ts')
                            sailor_id = entry.get('id')
                            displayid = entry.get('displayid')

                            if ts is None or sailor_id is None:
                                continue

                            # Count no-GPS entries separately
                            if entry.get('nogps'):
                                if displayid:
                                    last_displayid[sailor_id] = displayid
                                key = displayid or last_displayid.get(sailor_id, sailor_id)
                                if key not in sailors:
                                    sailors[key] = {
                                        'points': 0,
                                        'first_ts': ts,
                                        'last_ts': ts,
                                        'id': sailor_id
                                    }
                                if displayid:
                                    sailors[key]['displayid'] = displayid
                                sailors[key]['nogps_points'] = sailors[key].get('nogps_points', 0) + 1
                                if ts < sailors[key]['first_ts']:
                                    sailors[key]['first_ts'] = ts
                                if ts > sailors[key]['last_ts']:
                                    sailors[key]['last_ts'] = ts
                                continue

                            point_count += 1

                            if start_ts is None or ts < start_ts:
                                start_ts = ts
                            if end_ts is None or ts > end_ts:
                                end_ts = ts

                            # Key on the display name; a record that transiently
                            # lacks displayid uses the tracker's last-seen name
                            # (forward-fill), falling back to sailor_id only if the
                            # tracker has not been named yet.
                            if displayid:
                                last_displayid[sailor_id] = displayid
                            key = displayid or last_displayid.get(sailor_id, sailor_id)

                            if key not in sailors:
                                sailors[key] = {
                                    'points': 0,
                                    'first_ts': ts,
                                    'last_ts': ts,
                                    'id': sailor_id  # Store original tracker ID
                                }
                            # Keep the latest display name seen (for label/search)
                            if displayid:
                                sailors[key]['displayid'] = displayid

                            sailors[key]['points'] += 1
                            if ts < sailors[key]['first_ts']:
                                sailors[key]['first_ts'] = ts
                            if ts > sailors[key]['last_ts']:
                                sailors[key]['last_ts'] = ts

                        except json.JSONDecodeError:
                            continue
            except Exception as e:
                log(f"[SUMMARY] Error reading {log_file}: {e}")
                continue

            if point_count > 0:
                log_entry = {
                    'file': log_file.name,
                    'index': rotation_idx,
                    'start_ts': start_ts,
                    'end_ts': end_ts,
                    'point_count': point_count,
                    'sailors': sailors
                }

                # Find applicable course for this log segment
                event_dir = log_dir.parent
                course_info = find_applicable_course(event_dir, end_ts)
                if course_info:
                    log_entry['course'] = course_info[0]
                    log_entry['course_mtime'] = course_info[1]

                logs_data.append(log_entry)

        if not logs_data:
            continue

        # Sort by start time (most recent first for display)
        logs_data.sort(key=lambda x: x.get('start_ts', 0), reverse=True)

        try:
            with summary_lock(summary_file):
                # The logs changed while being scanned (e.g. Clear Tracks rotated one):
                # this snapshot may be partial, so don't write it or match edits to it;
                # the next pass regenerates from a consistent set.
                now_files = [f for f in log_dir.iterdir()
                             if (m := date_pattern.match(f.name)) and m.group(1) == date_str]
                if logs_signature(now_files) != sig:
                    log(f"[SUMMARY] {date_str}: logs changed during the scan, retrying next pass")
                    continue
                preserve_summary_edits(summary_file, logs_data)
                summary = {
                    'date': date_str,
                    'generated': time.time(),
                    'generated_iso': datetime.now().isoformat(),
                    'logs_sig': sig,
                    'logs': logs_data
                }
                save_json_atomic(summary_file, summary)
            updated_count += 1
            total_points = sum(log['point_count'] for log in logs_data)
            log(f"[SUMMARY] Generated {summary_file.name}: {len(logs_data)} logs, {total_points} points")
        except Exception as e:
            log(f"[SUMMARY] Error writing {summary_file}: {e}")

    return updated_count


from protocol_GT06 import (GT06Listener, GT06Connection, load_gt06_config,
                           _atomic_write_json)
from protocol_JT808 import JT808Listener, load_jt808_config
import signon
import signon_poster


# An event's URL slug: /<slug>/event.html is event.html?eid=N (Apache rewrites the path
# from slugs.map; pages find the event from slugs.js)
EVENT_SLUG_RE = re.compile(r'^[a-z][a-z0-9-]{1,39}$')
# never slugs: top-level names in the web root, or that may be one day
RESERVED_SLUGS = {'api', 'app', 'beta', 'css', 'js', 'events', 'install', 'logs', 'static',
                  'index', 'www', 'admin', 'manage', 'images', 'img', 'fonts', 'assets'}


# ---- event settings an event admin can override (home.html Event Settings) ----
# The manager's values (manage.html) are the defaults; an event admin's values are kept apart
# in the event's "admin_overrides" and win over them.

def _setting_str(maxlen):
    def check(v, override=False):
        if not isinstance(v, str):
            raise ValueError("must be text")
        v = v.strip()
        if override and len(v) > maxlen:     # the event admin's (the manager's aren't limited)
            raise ValueError(f"at most {maxlen} characters")
        return v
    return check


def _setting_bool(v, override=False):
    if not isinstance(v, bool):
        raise ValueError("must be true or false")
    return v


_TIMEZONES = None


def _setting_timezone(v, override=False):
    """an IANA timezone (not zoneinfo's extras such as Factory or posix/..., which browsers reject)"""
    global _TIMEZONES
    if _TIMEZONES is None:
        import zoneinfo
        _TIMEZONES = {z for z in zoneinfo.available_timezones()
                      if z not in ('Factory', 'localtime') and not z.startswith(('posix/', 'right/'))} | {'UTC'}
    if not isinstance(v, str) or v not in _TIMEZONES:
        raise ValueError("unknown timezone")
    return v


def _coord(v, limit):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) > limit:
        raise ValueError("latitude/longitude out of range")
    return round(float(v), 6)


def _setting_home(v, override=False):
    """{"lat": .., "lon": ..}: both numbers, or both null (no home)"""
    if not isinstance(v, dict) or set(v) != {'lat', 'lon'}:
        raise ValueError('must be {"lat": .., "lon": ..}')
    lat, lon = _coord(v['lat'], 90), _coord(v['lon'], 180)
    if (lat is None) != (lon is None):
        raise ValueError("needs both latitude and longitude, or neither")
    return {'lat': lat, 'lon': lon}


def _setting_tracker_password(v, override=False):
    """a list, or comma-separated text; an event admin can't leave it empty (that would let
    any tracker in)"""
    if isinstance(v, str):
        v = v.split(',')
    if not isinstance(v, list):
        raise ValueError("must be a list")
    out = []
    for p in v:
        if not isinstance(p, str):
            raise ValueError("must be text")
        p = p.strip()
        if not p:
            continue
        if ',' in p or len(p) > 64:
            raise ValueError("at most 64 characters each, no commas")
        if p not in out:
            out.append(p)
    if len(out) > 10:
        raise ValueError("at most 10")
    if override and not out:
        raise ValueError("is required")
    return out


def _setting_color(v, override=False):
    """"#rrggbb", or "" for the pages' default (orange, which is stored as "")"""
    if not isinstance(v, str) or not (v == "" or re.fullmatch(r'#[0-9a-fA-F]{6}', v)):
        raise ValueError('must be a colour like "#f97316", or empty')
    v = v.lower()
    return "" if v == "#f97316" else v


FINISH_LISTS = ('tracked', 'signon')


def _setting_finish_list(v, override=False):
    """where the Finish Recorder's sailors come from: live tracking or the sign-on list"""
    if v not in FINISH_LISTS:
        raise ValueError("must be tracked or signon")
    return v


# key -> (default, check). "home" is the home_lat/home_lon pair.
EVENT_SETTINGS = {
    'description': ("", _setting_str(4000)),
    'timezone': ("Australia/Sydney", _setting_timezone),
    'home_location': ("", _setting_str(200)),
    'home': ({'lat': None, 'lon': None}, _setting_home),
    'assist_enabled': (True, _setting_bool),
    'enable_simulator': (False, _setting_bool),
    'enable_signon': (False, _setting_bool),
    'enable_sleep': (False, _setting_bool),
    'finish_recorder': (True, _setting_bool),
    'finish_list': ('tracked', _setting_finish_list),
    'mark_laying': (True, _setting_bool),         # the Mark Laying links
    'align_magnetic': (False, _setting_bool),     # Transform's Align to wind in degrees magnetic
    'tracker_password': ([], _setting_tracker_password),
    'mark_color': ("", _setting_color),     # course marks and pins without their own colour
}


def _base_setting_raw(event: dict, key: str):
    """The manager's stored value of a setting (MISSING if not set)"""
    if key == 'home':
        if event.get('home_lat') is None and event.get('home_lon') is None:
            return _MISSING
        return {'lat': event.get('home_lat'), 'lon': event.get('home_lon')}
    return event.get(key, _MISSING)


_MISSING = object()


def _put_setting(d: dict, key: str, value):
    if key == 'home':
        d['home_lat'], d['home_lon'] = value['lat'], value['lon']
    else:
        d[key] = copy.deepcopy(value)


def check_manager_settings(updates: dict) -> dict:
    """A manager create/update's event settings checked and in their stored form (raises
    ValueError naming the field); other fields are passed through"""
    out = dict(updates)
    if 'admin_overrides' in out:
        raise ValueError("admin_overrides: use clear_admin_overrides")
    for key, (default, check) in EVENT_SETTINGS.items():
        if key == 'home':
            if 'home_lat' in out or 'home_lon' in out:
                if 'home_lat' not in out or 'home_lon' not in out:
                    raise ValueError("home_lat and home_lon go together")
                try:
                    h = _setting_home({'lat': out['home_lat'], 'lon': out['home_lon']})
                except ValueError as e:
                    raise ValueError(f"home location: {e}")
                out['home_lat'], out['home_lon'] = h['lat'], h['lon']
            continue
        if key in out:
            if key in ('description', 'home_location') and out[key] is None:
                out[key] = ""
            try:
                out[key] = check(out[key])
            except ValueError as e:
                raise ValueError(f"{key}: {e}")
    return out


# responses carrying event settings (tracker passwords): not cached, no referrer
SETTINGS_HEADERS = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}


class EventManager:
    """Manages multiple events with their configurations and passwords."""

    def __init__(self, events_file: Path, html_dir: Path):
        self.events_file = events_file
        self.html_dir = html_dir
        self.events: dict[int, dict] = {}
        self.manager_password: str = ""
        self.next_eid: int = 1
        self._lock = threading.Lock()
        self._bad_settings_logged = set()   # (eid, key, where) logged once
        # called (eid, timezone) after an event's effective timezone changes
        self.on_timezone_change = None
        self._load_events()

    def _load_events(self):
        """Load events from JSON file."""
        if not self.events_file.exists():
            log(f"[EVENTS] No events file found at {self.events_file}")
            return

        try:
            with open(self.events_file, 'r') as f:
                data = json.load(f)
            self.manager_password = data.get('manager_password', '')
            self.next_eid = data.get('next_eid', 1)
            # Load events, converting string keys to int
            events_data = data.get('events', {})
            for eid_str, event in events_data.items():
                try:
                    eid = int(eid_str)
                    # Normalize tracker_password to list
                    tp = event.get('tracker_password', '')
                    if isinstance(tp, str):
                        event['tracker_password'] = [tp] if tp else []
                    # Normalize priority to int — a hand-edited non-int would
                    # break the public list sort
                    try:
                        event['priority'] = int(event.get('priority', 0))
                    except (TypeError, ValueError):
                        event['priority'] = 0
                    self.events[eid] = event
                except ValueError:
                    log(f"[EVENTS] Skipping invalid event ID: {eid_str}")
            log(f"[EVENTS] Loaded {len(self.events)} events from {self.events_file}")
        except Exception as e:
            log(f"[EVENTS] Error loading events file: {e}")
        # a hand-edited slug that's invalid, reserved or another event's: not used
        seen = set()
        for eid in sorted(self.events):
            ev = self.events[eid]
            slug = ev.get('slug')
            if slug is None:
                continue
            # (of duplicates, the highest eid keeps it: check_slug sees the later ones)
            err = self.check_slug(slug, eid) if slug != '' else "empty slug"
            if not err and slug in seen:
                err = f"slug '{slug}' is already used by another event"
            if err:
                log(f"[EVENTS] ERROR: event {eid}: {err}: not used")
                ev.pop('slug', None)
            else:
                seen.add(slug)
        try:
            self._write_slug_files()
        except Exception as e:
            log(f"[EVENTS] ERROR writing the slug files: {e}")

    def check_slug(self, slug, eid: int | None = None) -> str | None:
        """Error message for a slug that can't be used for event eid, else None
        ('' clears it). Call with the lock held."""
        if slug == '':
            return None
        if not isinstance(slug, str) or not EVENT_SLUG_RE.match(slug):
            return "slug must be 2-40 characters: lower case letters, digits and -, starting with a letter"
        if slug in RESERVED_SLUGS or (self.html_dir and (self.html_dir / slug).exists()):
            return f"slug '{slug}' is reserved"
        for other, ev in self.events.items():
            if other != eid and ev.get('slug') == slug:
                return f"slug '{slug}' is already used by event {other}"
        return None

    def slug_eid(self, slug: str) -> int | None:
        with self._lock:
            return next((eid for eid, ev in self.events.items() if ev.get('slug') == slug), None)

    def _write_slug_files(self):
        """slugs.js in the web root (pages map a /<slug>/ path to the event) and slugs.map
        beside the events file (Apache's RewriteMap of the slug paths it rewrites)"""
        slugs = {ev['slug']: eid for eid, ev in sorted(self.events.items()) if ev.get('slug')}
        files = []
        if self.html_dir:
            files.append((self.html_dir / 'slugs.js',
                          "// written by the tracker server: event URL slugs -> event ids\n"
                          f"window.EVENT_SLUGS = {json.dumps(slugs)};\n"))
        files.append((self.events_file.parent / 'slugs.map',
                      "# written by the tracker server: event URL slug -> event id (Apache RewriteMap)\n" +
                      ''.join(f"{slug} {eid}\n" for slug, eid in slugs.items())))
        for path, text in files:     # raises OSError if one can't be written
            if path.exists() and path.read_bytes() == text.encode():
                continue
            tmp = path.with_name(path.name + '.tmp')
            tmp.write_text(text)
            tmp.rename(path)

    def _set_slug(self, eid: int, slug: str):
        """Set (or with '' clear) event eid's slug and publish the slug files; on a write
        failure, put the old slug back and raise. Call with the lock held, slug checked."""
        event = self.events[eid]
        old = event.get('slug')
        if slug:
            event['slug'] = slug
        else:
            event.pop('slug', None)
        try:
            self._write_slug_files()
        except Exception as e:
            if old:
                event['slug'] = old
            else:
                event.pop('slug', None)
            try:
                self._write_slug_files()
            except Exception:
                pass
            raise RuntimeError(f"couldn't publish the slug: {e}")

    def _save_events(self, strict: bool = False):
        """Save events to JSON file (atomic write). strict: raise RuntimeError if it can't
        be saved (else logged)."""
        output = {
            "next_eid": self.next_eid,
            "manager_password": self.manager_password,
            "events": {str(eid): event for eid, event in self.events.items()}
        }
        try:
            tmp_file = self.events_file.with_suffix('.tmp')
            with open(tmp_file, 'w') as f:
                json.dump(output, f, indent=2)
            tmp_file.rename(self.events_file)
        except Exception as e:
            log(f"[EVENTS] Error saving events file: {e}")
            if strict:
                raise RuntimeError(f"couldn't save the events file: {e}")
            return
        try:    # saved: a failure to log it isn't a failure to save
            log(f"[EVENTS] Saved {len(self.events)} events to {self.events_file}")
        except Exception:
            pass

    def _logged_once(self, eid, key, where) -> bool:
        k = (eid, key, where)
        if k in self._bad_settings_logged:
            return True
        self._bad_settings_logged.add(k)
        return False

    def _base_setting(self, eid: int, event: dict, key: str):
        """The manager's value of a setting, or its default (also for an unusable stored one)"""
        default, check = EVENT_SETTINGS[key]
        raw = _base_setting_raw(event, key)
        if raw is _MISSING:
            return copy.deepcopy(default)
        if key == 'tracker_password':
            # lenient: a stored password is never dropped (an empty list lets any tracker in)
            if isinstance(raw, str):
                return [raw] if raw else []
            if isinstance(raw, list):
                return [p for p in raw if isinstance(p, str) and p]
        try:
            return check(raw)
        except ValueError:
            if not self._logged_once(eid, key, 'base'):
                log(f"[EVENTS] Event {eid}: stored {key} is unusable, using the default")
            return copy.deepcopy(default)

    def _overrides(self, eid: int, event: dict) -> dict:
        """The event admin's usable overrides (unknown keys and bad values left out)"""
        out = {}
        ov = event.get('admin_overrides')
        if not isinstance(ov, dict):
            return out
        for key, value in ov.items():
            if key not in EVENT_SETTINGS:
                if not self._logged_once(eid, key, 'unknown'):
                    log(f"[EVENTS] Event {eid}: ignoring admin override of {key!r}")
                continue
            try:
                out[key] = EVENT_SETTINGS[key][1](value, override=True)
            except ValueError:
                if not self._logged_once(eid, key, 'override'):
                    log(f"[EVENTS] Event {eid}: admin override of {key} is unusable, ignored")
        return out

    def _effective(self, eid: int, event: dict) -> dict:
        """The event as used: the manager's settings with the event admin's overrides on top.
        A copy, without admin_overrides. Call with the lock held."""
        eff = {k: v for k, v in event.items() if k != 'admin_overrides'}
        eff['sleep_schedule'] = copy.deepcopy(event.get('sleep_schedule'))
        ov = self._overrides(eid, event)
        for key in EVENT_SETTINGS:
            _put_setting(eff, key, ov[key] if key in ov else self._base_setting(eid, event, key))
        return eff

    def admin_settings(self, eid: int) -> dict | None:
        """Event Settings for the event admin: the values used, the manager's, and which are
        the event admin's"""
        with self._lock:
            event = self.events.get(eid)
            if event is None:
                return None
            return self._settings_view(eid, event)

    def _settings_view(self, eid: int, event: dict) -> dict:
        ov = self._overrides(eid, event)
        defaults = {k: self._base_setting(eid, event, k) for k in EVENT_SETTINGS}
        return {"name": event.get("name", f"Event {eid}"),
                "settings": {k: copy.deepcopy(ov.get(k, defaults[k])) for k in EVENT_SETTINGS},
                "defaults": defaults,
                "overridden": sorted(ov)}

    def update_admin_settings(self, eid: int, set_: dict, reset: list) -> dict | None:
        """An event admin's change: set_ overrides settings, reset ones go back to the
        manager's. All or nothing. Returns the new settings view (None: no such event);
        raises ValueError for a bad request, RuntimeError if it couldn't be saved."""
        if not isinstance(set_, dict) or not isinstance(reset, list):
            raise ValueError("set must be an object and reset a list")
        cleaned = {}
        for key, value in set_.items():
            if key not in EVENT_SETTINGS:
                raise ValueError(f"{key} can't be changed here")
            try:
                cleaned[key] = EVENT_SETTINGS[key][1](value, override=True)
            except ValueError as e:
                raise ValueError(f"{key}: {e}")
        for key in reset:
            if not isinstance(key, str) or key not in EVENT_SETTINGS:
                raise ValueError(f"{key} can't be changed here")
            if key in cleaned:
                raise ValueError(f"{key} both set and reset")
        with self._lock:
            event = self.events.get(eid)
            if event is None:
                return None
            old_tz = self._effective(eid, event)['timezone']
            before = copy.deepcopy(event)
            try:
                ov = event.get('admin_overrides')
                ov = dict(ov) if isinstance(ov, dict) else {}
                ov.update(cleaned)
                for key in reset:
                    ov.pop(key, None)
                event['admin_overrides'] = ov
                event['updated'] = time.time()
                event['updated_iso'] = datetime.now().isoformat()
                self._save_events(strict=True)
            except Exception:
                event.clear()
                event.update(before)
                raise
            new_tz = self._effective(eid, event)['timezone']
            view = self._settings_view(eid, event)
        log(f"[EVENTS] Event {eid} admin settings: set {sorted(cleaned)} reset {sorted(set(reset))}")
        if new_tz != old_tz:
            self._timezone_changed(eid, new_tz)
        return view

    def _timezone_changed(self, eid: int, tz: str):
        """(without the lock held)"""
        if self.on_timezone_change:
            try:
                self.on_timezone_change(eid, tz)
            except Exception as e:
                log(f"[EVENTS] Event {eid}: applying timezone {tz}: {e}")

    def get_event(self, eid: int) -> dict | None:
        """Get event by ID."""
        with self._lock:
            event = self.events.get(eid)
            return self._effective(eid, event) if event is not None else None

    def list_events(self) -> list[int]:
        """Get list of all event IDs."""
        with self._lock:
            return list(self.events.keys())

    def get_public_events(self) -> list[dict]:
        """Get list of active (non-archived) events without passwords."""
        with self._lock:
            result = []
            for eid, raw in self.events.items():
                if not raw.get('archived', False):
                    event = self._effective(eid, raw)
                    result.append({
                        "eid": eid,
                        "name": event.get("name", f"Event {eid}"),
                        "description": event.get("description", ""),
                        "timezone": event.get("timezone", "Australia/Sydney"),
                        "home_location": event.get("home_location", ""),
                        "home_lat": event.get("home_lat"),
                        "home_lon": event.get("home_lon"),
                        "has_registration": bool(event.get("admin_emails")),
                        "enable_simulator": event.get("enable_simulator", False),
                        "enable_sleep": event.get("enable_sleep", False),
                        "enable_signon": event.get("enable_signon") is True,
                        "finish_recorder": event.get("finish_recorder") is not False,
                        "finish_list": event.get("finish_list", "tracked"),
                        "mark_laying": event.get("mark_laying") is not False,
                        "align_magnetic": event.get("align_magnetic") is True,
                        "mark_color": event.get("mark_color", ""),
                        "priority": event.get("priority", 0),
                        "slug": event.get("slug") or None,
                    })
            # Higher priority first, then by name
            result.sort(key=lambda e: (-e.get("priority", 0), e.get("name", "")))
            return result

    def get_all_events(self) -> list[dict]:
        """Get list of all events with full details (for manager)."""
        with self._lock:
            result = []
            for eid, event in self.events.items():
                ov = self._overrides(eid, event)
                if 'tracker_password' in ov:
                    ov['tracker_password'] = True
                item = {"eid": eid, **copy.deepcopy(event), "admin_overrides": ov}
                item.setdefault('finish_recorder', True)
                item.setdefault('mark_laying', True)
                result.append(item)
            # Sort by eid
            result.sort(key=lambda e: e.get("eid", 0))
            return result

    def create_event(self, name: str, description: str,
                     admin_password: str, tracker_password="",
                     timezone: str = "Australia/Sydney",
                     home_location: str = "", home_lat: float = None,
                     home_lon: float = None, slug: str = '', extra: dict | None = None) -> int:
        """Create new event, return event ID: all of it (with its slug, its data directory
        and the extra update_event fields) or none of it. Raises ValueError for a slug or
        extra field that can't be used, RuntimeError if it couldn't be saved."""
        extra = check_manager_settings(extra or {})
        f = check_manager_settings({'description': description, 'timezone': timezone,
                                    'home_location': home_location, 'home_lat': home_lat,
                                    'home_lon': home_lon, 'tracker_password': tracker_password})
        description, timezone, home_location = f['description'], f['timezone'], f['home_location']
        home_lat, home_lon, tracker_password = f['home_lat'], f['home_lon'], f['tracker_password']
        has_sched = 'sleep_schedule' in extra
        cleaned_sched = clean_sleep_schedule(extra['sleep_schedule']) if has_sched and extra['sleep_schedule'] else None
        # Normalize tracker_password to list
        if isinstance(tracker_password, str):
            tracker_password = [tracker_password] if tracker_password else []
        with self._lock:
            err = self.check_slug(slug)
            if err:
                raise ValueError(err)
            eid = self.next_eid
            self.next_eid += 1
            self.events[eid] = {
                "name": name,
                "description": description,
                "admin_password": admin_password,
                "tracker_password": tracker_password,
                "timezone": timezone,
                "home_location": home_location,
                "home_lat": home_lat,
                "home_lon": home_lon,
                "archived": False,
                "assist_enabled": True,  # Whether assist button is available to users
                "idle_interval": 0,  # Idle heartbeat interval in seconds (0=disabled)
                "priority": 0,  # Higher priority sorts first on the main page
                "enable_simulator": False,  # Show "Start Simulator" in the admin panel
                "enable_sleep": False,  # Show "All SLEEP" in the admin panel
                "finish_recorder": True,  # Finish Recorder and Results on live tracking
                "mark_laying": True,  # Mark Laying links (home page, courses menu)
                "align_magnetic": False,  # Transform's Align to wind in degrees magnetic
                "created": time.time(),
                "created_iso": datetime.now().isoformat()
            }
            try:
                self._ensure_event_dir(eid)     # (an empty directory left by a failure is harmless)
                if slug:
                    self._set_slug(eid, slug)
                self._apply_update(eid, extra, has_sched, cleaned_sched, None)   # and saves
            except Exception:
                # nothing of it kept: not in memory, the routes or (the next) eid
                del self.events[eid]
                self.next_eid -= 1
                if slug:
                    try:
                        self._write_slug_files()
                    except Exception:
                        pass
                raise
            log(f"[EVENTS] Created event {eid}: {name} (timezone: {timezone}, location: {home_location})")
            if extra.get('admin_emails'):
                try:
                    update_postfix_virtual_aliases()
                except Exception as e:
                    log(f"[EVENTS] Failed to update postfix aliases: {e}")
            return eid

    def update_event(self, eid: int, updates: dict) -> bool:
        """Update event properties (name, description, passwords, timezone,
        location, sleep_schedule override). Raises ValueError on an invalid
        sleep_schedule (caught by the PATCH handler)."""
        # Validate the per-event sleep-schedule override BEFORE any mutation, so
        # a bad value can't leave the in-memory event half-updated.
        cleaned_sched = None
        has_sched = 'sleep_schedule' in updates
        if has_sched and updates['sleep_schedule']:
            cleaned_sched = clean_sleep_schedule(updates['sleep_schedule'])
        updates = check_manager_settings(updates)
        if 'clear_admin_overrides' in updates:
            c = updates['clear_admin_overrides']
            if c is not None and not (isinstance(c, list) and all(isinstance(k, str) and k in EVENT_SETTINGS for k in c)):
                raise ValueError("clear_admin_overrides: null or a list of settings")
        with self._lock:
            if eid not in self.events:
                return False
            old_tz = self._effective(eid, self.events[eid])['timezone']
            if 'slug' in updates:
                slug = updates['slug'] if updates['slug'] is not None else ''
                if isinstance(slug, str):
                    slug = slug.strip().lower()
                err = self.check_slug(slug, eid)
                if err:
                    raise ValueError(err)
            # all of the update or none of it (in memory, events.json and the slug files)
            before = copy.deepcopy(self.events[eid])
            try:
                self._apply_update(eid, updates, has_sched, cleaned_sched,
                                   slug if 'slug' in updates else None)
            except Exception:
                self.events[eid].clear()            # in place: others may hold the dict
                self.events[eid].update(before)
                if 'slug' in updates:
                    try:
                        self._write_slug_files()
                    except Exception:
                        pass
                raise
            new_tz = self._effective(eid, self.events[eid])['timezone']
            # passwords never go in the log
            log(f"[EVENTS] Updated event {eid}: " +
                str({k: ('<hidden>' if 'password' in k else v) for k, v in updates.items()}))
        if new_tz != old_tz:
            self._timezone_changed(eid, new_tz)
        with self._lock:
            # Update postfix virtual aliases if admin_emails changed
            if 'admin_emails' in updates or 'name' in updates:
                try:
                    update_postfix_virtual_aliases()
                except Exception as e:
                    log(f"[EVENTS] Failed to update postfix aliases: {e}")
            return True

    def _apply_update(self, eid: int, updates: dict, has_sched: bool, cleaned_sched, slug):
        """update_event's changes and save (raises if not saved). Call with the lock held."""
        if slug is not None:
            self._set_slug(eid, slug)
        event = self.events[eid]
        # Only allow updating certain fields (sleep_schedule handled below)
        allowed_fields = ['name', 'description', 'archived', 'assist_enabled',
                          'idle_interval', 'admin_emails', 'enable_simulator', 'enable_sleep',
                          'enable_signon', 'admin_password', 'tracker_password', 'timezone',
                          'home_location', 'home_lat', 'home_lon', 'priority', 'finish_recorder',
                          'finish_list', 'mark_color', 'mark_laying', 'align_magnetic']
        for field in allowed_fields:
            if field in updates:
                event[field] = updates[field]
        # idle_interval is a number of seconds (0 = off); it is sent to clients and shown in pages
        if 'idle_interval' in updates:
            try:
                event['idle_interval'] = max(0, min(86400, int(updates['idle_interval'])))
            except (TypeError, ValueError):
                event['idle_interval'] = 0
        # Coerce priority to int — a non-int would break the public list sort
        if 'priority' in updates:
            try:
                event['priority'] = int(updates['priority'])
            except (TypeError, ValueError):
                event['priority'] = 0
        if 'enable_signon' in updates:
            event['enable_signon'] = updates['enable_signon'] is True
        # the manager clears the event admin's changes: all (null) or the listed settings
        if 'clear_admin_overrides' in updates:
            c = updates['clear_admin_overrides']
            ov = event.get('admin_overrides')
            ov = dict(ov) if isinstance(ov, dict) else {}
            for k in (list(ov) if c is None else c):
                ov.pop(k, None)
            event['admin_overrides'] = ov
        # Per-event night-sleep override (None falls back to global default).
        if has_sched:
            event['sleep_schedule'] = cleaned_sched
        # Normalize tracker_password to list
        if 'tracker_password' in updates:
            tp = event['tracker_password']
            if isinstance(tp, str):
                event['tracker_password'] = [tp] if tp else []
        event['updated'] = time.time()
        event['updated_iso'] = datetime.now().isoformat()
        self._save_events(strict=True)

    def _ensure_event_dir(self, eid: int):
        """Ensure event data directory exists."""
        event_dir = self.html_dir / str(eid)
        logs_dir = event_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log(f"[EVENTS] Ensured directory exists: {event_dir}")

    def get_event_data_dir(self, eid: int) -> Path:
        """Get data directory for event, creating if needed."""
        event_dir = self.html_dir / str(eid)
        if not event_dir.exists():
            self._ensure_event_dir(eid)
        return event_dir

    def get_event_state(self, eid: int) -> str | None:
        """Return the explicit event-scope tracking state, or None if unset.

        Distinguishing "explicitly idle" from "never set" matters for the
        login handler: an explicit choice (made via /admin/start-all,
        /admin/stop-all, or /admin/state) must override any per-sailor
        persisted state, while an unset event falls through to the
        persisted-per-sailor signal.
        """
        with self._lock:
            event = self.events.get(eid)
            if not event:
                return None
            return event.get("event_state")

    def get_event_state_updated(self, eid: int) -> float:
        """Epoch of the last event-wide state change, 0 if never set."""
        with self._lock:
            return (self.events.get(eid) or {}).get("event_state_updated") or 0

    def set_event_state(self, eid: int, state: str, idle_submode: str | None = None) -> bool:
        """Set the event-scope tracking state ("tracking" or "idle"). Persisted to events.json.

        When state="idle", idle_submode picks "race" (default) or "overnight".
        Switching to "tracking" always clears the idle_submode back to "race".
        """
        if state not in ("tracking", "idle"):
            return False
        if idle_submode is not None and idle_submode not in ("race", "overnight"):
            return False
        with self._lock:
            if eid not in self.events:
                return False
            self.events[eid]["event_state"] = state
            self.events[eid]["event_state_updated"] = time.time()
            if state == "tracking":
                # Leaving idle entirely — reset submode so a future /admin/stop
                # without an explicit submode goes back to race-day idle.
                self.events[eid]["idle_submode"] = "race"
            elif idle_submode is not None:
                self.events[eid]["idle_submode"] = idle_submode
            self._save_events()
            sub_str = f" submode={self.events[eid].get('idle_submode')}" if state == "idle" else ""
            log(f"[EVENTS] Event {eid} state set to '{state}'{sub_str}")
            return True

    def get_event_idle_submode(self, eid: int) -> str:
        """Return the persisted idle-submode for an event. Default 'race'."""
        with self._lock:
            event = self.events.get(eid)
            if not event:
                return "race"
            return event.get("idle_submode", "race")


def write_current_positions(positions: dict, positions_file: Path, user_overrides: dict | None = None, position_tails: dict | None = None):
    """Write current positions to a JSON file for web UI consumption."""
    # Deduplicate did entries: if two positions share the same did,
    # clear did from the older one (keep position, just remove did link)
    did_map: dict[str, list[tuple[str, float]]] = {}
    for sid, pos in positions.items():
        did = pos.get("did")
        if did:
            did_map.setdefault(did, []).append((sid, pos.get("last_seen", 0)))
    for did, entries in did_map.items():
        if len(entries) > 1:
            entries.sort(key=lambda x: x[1], reverse=True)
            for sid, last_seen in entries[1:]:
                del positions[sid]["did"]
                log(f"[CLEANUP] Cleared duplicate did={did} from {sid} (keeping in {entries[0][0]})")

    # Apply user overrides for display (name, role, hidden, info)
    display_positions = {}
    for sailor_id, pos in positions.items():
        display_pos = pos.copy()
        # Merge the global GT06 default (name/hide) UNDER the per-event override, so a
        # per-event users.json entry wins but gt06_users.json provides the default.
        default = _gt06_user_defaults.get(sailor_id)
        override = get_user_override(user_overrides, sailor_id, pos.get("did"))
        merged = {**(default or {}), **(override or {})}
        if merged:
            if merged.get('name'):
                display_pos['name'] = merged['name']
                display_pos['displayid'] = merged['name']
            if 'role' in merged:
                display_pos['role'] = merged['role']
            if merged.get('hidden'):
                display_pos['hidden'] = True
            else:
                display_pos.pop('hidden', None)
            if 'info' in merged:
                display_pos['info'] = merged['info']
            if merged.get('division'):
                display_pos['division'] = merged['division']
        # Add position tail if available (last 20 seconds of positions)
        if position_tails and sailor_id in position_tails:
            display_pos['tail'] = position_tails[sailor_id]
        display_positions[sailor_id] = display_pos

    output = {
        "updated": time.time(),
        "updated_iso": datetime.now().isoformat(),
        "sailors": display_positions
    }
    # Write atomically to avoid partial reads
    # Use absolute paths to avoid issues when working directory differs
    try:
        positions_file = positions_file.resolve()
        tmp_file = positions_file.with_suffix('.tmp')
        with open(tmp_file, 'w') as f:
            json.dump(output, f, indent=2)
        tmp_file.rename(positions_file)
    except OSError as e:
        log(f"[WARNING] Failed to write positions file: {e}")


class DailyLogger:
    """Handles daily log file rotation."""

    def __init__(self, log_dir: Path, tz_name: str = "Australia/Sydney"):
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.current_date = None
        self.log_fh = None
        self._write_lock = threading.Lock()
        # Store timezone for date calculations
        try:
            self.tz = ZoneInfo(tz_name)
        except Exception as e:
            log(f"[WARNING] Invalid timezone '{tz_name}', using Australia/Sydney: {e}")
            self.tz = ZoneInfo("Australia/Sydney")
        self._open_log_for_today()

    def _get_log_filename(self, d: date) -> Path:
        return self.log_dir / f"{d.strftime('%Y_%m_%d')}.jsonl"

    def _get_today_in_tz(self) -> date:
        """Get today's date in the configured timezone."""
        return datetime.now(self.tz).date()

    def _open_log_for_today(self):
        today = self._get_today_in_tz()
        if self.current_date != today:
            if self.log_fh:
                self.log_fh.close()
            self.current_date = today
            log_path = self._get_log_filename(today)
            self.log_fh = open(log_path, 'a')
            log(f"Logging to: {log_path}")

    def write(self, entry: dict):
        """Write a log entry, rolling over at midnight if needed."""
        with self._write_lock:
            self._open_log_for_today()
            self.log_fh.write(json.dumps(entry) + "\n")
            self.log_fh.flush()

    def close(self):
        with self._write_lock:
            if self.log_fh:
                self.log_fh.close()
                self.log_fh = None

    def clear_today(self):
        """Clear today's log file by rotating it to .1, .2, etc."""
        with self._write_lock:
            self._open_log_for_today()
            if self.log_fh:
                self.log_fh.close()
                self.log_fh = None
            log_path = self._get_log_filename(self._get_today_in_tz())
            # Rotate the file instead of truncating
            rotate_file(log_path)
            # Open a fresh log file
            self.log_fh = open(log_path, 'a')
            log(f"Cleared track log: {log_path}")

    def set_timezone(self, tz_name: str):
        """The event's timezone changed: later entries go in the new local date's file"""
        tz = ZoneInfo(tz_name)
        with self._write_lock:
            self.tz = tz
            if self.log_fh:
                self.log_fh.close()
            self.log_fh = None
            self.current_date = None
        log(f"Log timezone now {tz_name}")

    def merge_entries(self, date_str: str, new_entries: list[dict]):
        """Merge new entries into a JSONL log file, sorted by timestamp.

        Holds _write_lock for the entire read-modify-write to prevent
        DailyLogger.write() from appending during the merge. Uses
        temp file + atomic rename to prevent corruption.
        """
        import tempfile

        log_file = self.log_dir / f"{date_str}.jsonl"

        with self._write_lock:
            is_today = (date_str == self._get_today_in_tz().strftime('%Y_%m_%d'))
            # If merging into today's file, close the append handle first
            if is_today and self.log_fh:
                self.log_fh.flush()
                self.log_fh.close()
                self.log_fh = None

            try:
                # Read existing entries
                existing = []
                if log_file.exists():
                    with open(log_file, 'r') as f:
                        for line in f:
                            line = line.strip()
                            if line:
                                try:
                                    existing.append(json.loads(line))
                                except json.JSONDecodeError:
                                    pass  # Skip corrupt lines

                # Merge and sort by timestamp
                merged = existing + new_entries
                merged.sort(key=lambda e: e.get('ts', 0))

                # Write to temp file in same directory for atomic rename
                tmp_fd, tmp_path = tempfile.mkstemp(
                    dir=str(self.log_dir), suffix='.jsonl.tmp')
                try:
                    with os.fdopen(tmp_fd, 'w') as f:
                        for entry in merged:
                            f.write(json.dumps(entry) + '\n')
                    # Atomic replace
                    os.rename(tmp_path, str(log_file))
                    # Set mtime to the last entry's timestamp so mtime-based
                    # caching in the summary generator and compressor reflects
                    # the actual data content, not the upload time
                    if merged:
                        last_ts = merged[-1].get('ts', 0)
                        if last_ts > 0:
                            os.utime(str(log_file), (last_ts, last_ts))
                except Exception:
                    # Clean up temp file on failure
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                    raise
            finally:
                # If we closed today's file, force reopen on next write()
                if is_today:
                    self.current_date = None


class PositionTracker:
    """Handles position tracking state and processing."""

    # How many seconds of position history to keep for tails
    TAIL_DURATION_SECONDS = 20

    def __init__(self, positions_file: Path | None, daily_logger: DailyLogger | None):
        self.positions_file = positions_file
        self.daily_logger = daily_logger
        self.current_positions: dict[str, dict] = {}
        self.last_timestamp: dict[str, int] = {}
        self.last_sq: dict[str, int] = {}
        # Position tails: sailor_id -> list of [ts, lat, lon] for last 20 seconds
        self.position_tails: dict[str, list] = {}
        # GT06 blind-buffer backlog: interleaved replay fixes arrive stamped with
        # their old GPS time. They're "dup" vs the live high-water but are real,
        # never-seen positions filling an outage gap — log them to the daily track
        # (not the live map) so the recorded track has no hole.
        self.log_blind_backlog = True
        self.blind_backlog_min_lag = 5      # s; below this is a live near-dup
        self.blind_backlog_max_lag = 1800   # s; above this is clock-glitch garbage
        self.recent_logged_ts: dict[str, set] = {}  # sailor_id -> GPS-ts already in jsonl
        self._lock = threading.Lock()
        # Load existing state from positions file if it exists
        self._load_from_file()

    def _load_from_file(self):
        """Load position state from existing positions file on startup."""
        if not self.positions_file:
            return
        try:
            positions_path = self.positions_file.resolve()
            if not positions_path.exists():
                return
            with open(positions_path, 'r') as f:
                data = json.load(f)
            sailors = data.get('sailors', {})
            if not sailors:
                return
            with self._lock:
                for sailor_id, pos in sailors.items():
                    # Restore position data (excluding display overrides)
                    self.current_positions[sailor_id] = {
                        "id": pos.get("id", sailor_id),
                        "lat": pos.get("lat", 0),
                        "lon": pos.get("lon", 0),
                        "spd": pos.get("spd", 0),
                        "hdg": pos.get("hdg", 0),
                        "ast": pos.get("ast", False),
                        "bat": pos.get("bat", -1),
                        "sig": pos.get("sig", -1),
                        "role": pos.get("role", "sailor"),
                        "ver": pos.get("ver", ""),
                        "flg": pos.get("flg", {}),
                        "ts": pos.get("ts", 0),
                        "last_seen": pos.get("last_seen", 0),
                        "last_seen_iso": pos.get("last_seen_iso", ""),
                        "src_ip": pos.get("src_ip", "")
                    }
                    # Preserve idle/stopped/charging/bat_v across restart so
                    # admin overrides (set_idle) and start-all/stop-all see the
                    # correct state, and reconnecting trackers inherit it via
                    # the login handler.
                    for k in ("idle", "stopped", "idle_set_at", "sleep", "sleep_until", "chg", "bat_v"):
                        if k in pos:
                            self.current_positions[sailor_id][k] = pos[k]
                    if "did" in pos:
                        self.current_positions[sailor_id]["did"] = pos["did"]
                    # Restore timestamp and sq tracking for duplicate detection
                    if pos.get("ts"):
                        self.last_timestamp[sailor_id] = pos["ts"]
                    if pos.get("sq"):
                        self.last_sq[sailor_id] = pos["sq"]
            log(f"[STARTUP] Loaded {len(sailors)} positions from {positions_path}")
        except Exception as e:
            log(f"[STARTUP] Could not load positions file: {e}")

    def clear(self):
        """Clear all position state."""
        with self._lock:
            self.current_positions.clear()
            self.last_timestamp.clear()
            self.last_sq.clear()
            self.position_tails.clear()
            self.recent_logged_ts.clear()
        log("[ADMIN] Cleared internal position state")

    def process_position(self, sailor_id: str, lat: float, lon: float, speed: float,
                         heading: int, ts: int, assist: bool, battery: int, signal: int,
                         role: str, version: str, flags: dict, src_ip: str, source: str = "UDP",
                         battery_drain_rate: float | None = None, heart_rate: int | None = None,
                         os_version: str | None = None, horizontal_accuracy: float | None = None,
                         nsats: int | None = None,
                         skip_log: bool = False, stopped: bool = False,
                         pos_array: list | None = None, user_overrides: dict | None = None,
                         idle: bool = False, charging: bool | None = None,
                         sq: int = 0, did: str | None = None,
                         battery_voltage: float | None = None) -> bool:
        """
        Process a position update from any source (UDP or HTTP).
        Returns True if this was a new position, False if duplicate.
        If stopped=True, the user deliberately stopped tracking (vs losing signal).
        If pos_array is provided (1Hz mode), all positions are added to the tail.
        If idle=True, this is a heartbeat from an idle app (no GPS data).
        """
        recv_time = time.time()

        # Idle packets: update metadata but preserve existing position
        if idle:
            with self._lock:
                self.last_timestamp[sailor_id] = ts
                if sq > 0:
                    self.last_sq[sailor_id] = sq
                existing = self.current_positions.get(sailor_id, {})
                pos_data = {
                    "id": sailor_id,
                    "bat": battery,
                    "sig": signal,
                    "role": role,
                    "ver": version,
                    "flg": flags,
                    "ts": ts,
                    "last_seen": recv_time,
                    "last_seen_iso": datetime.fromtimestamp(recv_time).isoformat(),
                    "src_ip": src_ip,
                    "stopped": True,
                    "idle": True,
                    # an assist must survive packets without a fix
                    "ast": assist,
                }
                if did:
                    pos_data["did"] = did
                if charging is not None:
                    pos_data["chg"] = charging
                if battery_voltage is not None:
                    pos_data["bat_v"] = battery_voltage
                if os_version:
                    pos_data["os"] = os_version
                # Preserve existing lat/lon if user previously tracked
                if "lat" in existing and "lon" in existing:
                    pos_data["lat"] = existing["lat"]
                    pos_data["lon"] = existing["lon"]
                # Preserve per-sailor SLEEP (overnight) flag — set by
                # /admin/sleep, persisted to current_positions.json so
                # the state survives server restart and isn't clobbered
                # by MODE5 wake-cycle heartbeats.
                if existing.get("sleep"):
                    pos_data["sleep"] = True
                # Carry the manual-sleep expiry too — else a wake-cycle heartbeat
                # drops it and the unit loses its "wake in the morning" (or
                # sticky) override on the next reconnect.
                if "sleep_until" in existing:
                    pos_data["sleep_until"] = existing["sleep_until"]
                if "idle_set_at" in existing:
                    pos_data["idle_set_at"] = existing["idle_set_at"]
                self.current_positions[sailor_id] = pos_data

            bat_str = f"{battery}%" if battery >= 0 else "?"
            if battery_voltage is not None:
                bat_str += f"/{battery_voltage:.3f}V"
            if charging:
                bat_str += "+"
            sig_str = f"{signal}/4" if signal >= 0 else "?"
            flg_parts = []
            if flags.get("ps"):
                flg_parts.append("PS")
            if not flags.get("bo"):
                flg_parts.append("!BO")
            flg_str = f" [{','.join(flg_parts)}]" if flg_parts else ""
            assist_marker = " *** ASSIST REQUESTED ***" if assist else ""
            log(f"[{sailor_id}] Idle heartbeat bat={bat_str} sig={sig_str}{flg_str} [{source}] ip={src_ip}{assist_marker}")
            if assist:
                log(f"!!! SAILOR {sailor_id} REQUESTING ASSISTANCE (idle, no new fix) !!!")

            # Write current positions file (no log entry, no tail update)
            if self.positions_file:
                write_current_positions(self.current_positions, self.positions_file, user_overrides, self.position_tails)

            return True

        # GPS-wait packets: tracking active but no GPS fix yet (nsats=0 or missing lat/lon)
        no_gps = (nsats == 0) or (lat == 0.0 and lon == 0.0)
        if no_gps:
            if stopped:
                assist = False
            with self._lock:
                # Deliberately do NOT advance last_timestamp/last_sq here.
                # GPS-wait (nogps) heartbeats are stamped with ts=server-now
                # (see the GT06 heartbeat path), while real LOC fixes carry the
                # device's embedded gps_time. After a TCP reconnect a GT06
                # replays a buffered backlog whose gps_time lags wall-clock by
                # tens of seconds; if a nogps heartbeat pushed the dedup
                # high-water mark forward to "now", every real backlog fix would
                # then fail the `ts <= last_timestamp` dup check and be silently
                # dropped — freezing the track for the rest of the session
                # (observed on G334189/G334023, 2026-05-30). Heartbeats only
                # touch liveness/metadata below.
                existing = self.current_positions.get(sailor_id, {})
                pos_data = {
                    "id": sailor_id,
                    "bat": battery,
                    "sig": signal,
                    "role": role,
                    "ver": version,
                    "flg": flags,
                    "ts": ts,
                    "last_seen": recv_time,
                    "last_seen_iso": datetime.fromtimestamp(recv_time).isoformat(),
                    "src_ip": src_ip,
                    "nsats": 0,
                    "ast": assist,
                }
                if stopped:
                    pos_data["stopped"] = True
                if did:
                    pos_data["did"] = did
                if charging is not None:
                    pos_data["chg"] = charging
                if battery_voltage is not None:
                    pos_data["bat_v"] = battery_voltage
                if os_version:
                    pos_data["os"] = os_version
                # Preserve existing lat/lon if user previously tracked, and
                # keep that fix's GPS ts so the live view ages the marker from
                # when the *position* was taken (not now) — a nogps heartbeat
                # means "still alive, no new fix", so "last update" should stay
                # at the last real fix and visibly grow stale.
                if "lat" in existing and "lon" in existing:
                    pos_data["lat"] = existing["lat"]
                    pos_data["lon"] = existing["lon"]
                    if "ts" in existing:
                        pos_data["ts"] = existing["ts"]
                # Preserve per-sailor SLEEP flag — see comment on the
                # idle branch above for rationale.
                if existing.get("sleep"):
                    pos_data["sleep"] = True
                # Carry the manual-sleep expiry too — else a wake-cycle heartbeat
                # drops it and the unit loses its "wake in the morning" (or
                # sticky) override on the next reconnect.
                if "sleep_until" in existing:
                    pos_data["sleep_until"] = existing["sleep_until"]
                if "idle_set_at" in existing:
                    pos_data["idle_set_at"] = existing["idle_set_at"]
                self.current_positions[sailor_id] = pos_data

            bat_str = f"{battery}%" if battery >= 0 else "?"
            if battery_voltage is not None:
                bat_str += f"/{battery_voltage:.3f}V"
            if charging:
                bat_str += "+"
            sig_str = f"{signal}/4" if signal >= 0 else "?"
            flg_parts = []
            if flags.get("ps"):
                flg_parts.append("PS")
            if not flags.get("bo"):
                flg_parts.append("!BO")
            flg_str = f" [{','.join(flg_parts)}]" if flg_parts else ""
            label = "Stopped" if stopped else "GPS-wait heartbeat"
            assist_marker = " *** ASSIST REQUESTED ***" if assist else ""
            log(f"[{sailor_id}] {label} bat={bat_str} sig={sig_str}{flg_str} [{source}] ip={src_ip}{assist_marker}")
            if assist:
                log(f"!!! SAILOR {sailor_id} REQUESTING ASSISTANCE (no GPS fix) !!!")

            # Log GPS-wait entry (no lat/lon — WebUI skips entries without coordinates)
            if self.daily_logger:
                track_entry = {
                    "id": sailor_id,
                    "ts": ts,
                    "recv_ts": recv_time,
                    "nogps": True,
                    "ast": assist,
                    "bat": battery,
                    "sig": signal,
                    "role": _log_role(user_overrides, sailor_id, did, role),
                    "ver": version,
                    "flg": flags
                }
                if did:
                    track_entry["did"] = did
                if charging is not None:
                    track_entry["chg"] = charging
                if battery_voltage is not None:
                    track_entry["bat_v"] = battery_voltage
                if battery_drain_rate is not None:
                    track_entry["bdr"] = battery_drain_rate
                if os_version:
                    track_entry["os"] = os_version
                self.daily_logger.write(track_entry)

            # Write current positions file (no tail update for GPS-wait)
            if self.positions_file:
                write_current_positions(self.current_positions, self.positions_file, user_overrides, self.position_tails)

            return True

        with self._lock:
            # Check for duplicate using sequence number (preferred) or timestamp (fallback)
            is_dup = False
            if sailor_id in self.last_sq and sq > 0:
                # Use sequence number: same sq = retransmission, different sq = new packet
                if sq == self.last_sq[sailor_id]:
                    is_dup = True
            elif sailor_id in self.last_timestamp:
                # Fallback for clients that don't send sq (or sq=0)
                if ts <= self.last_timestamp[sailor_id]:
                    is_dup = True

            # source is event-prefixed in production (e.g. "[E8]GT06"); match the suffix.
            is_gt06 = source.endswith("GT06")

            if not is_dup:
                self.last_timestamp[sailor_id] = ts
                if sq > 0:
                    self.last_sq[sailor_id] = sq
                # Note the logged ts for blind dedup, atomically with the high-water
                # update so a concurrent backlog call can't double-log this fix.
                if is_gt06 and self.log_blind_backlog and self.daily_logger and not skip_log:
                    self._note_logged_ts(sailor_id, ts)

            # GT06 blind-buffer backlog: a dup-by-timestamp GT06 fix that is a real,
            # never-logged position sitting a sane amount behind wall-clock. Reserve
            # it under the lock (atomic check-and-set vs threaded callers); the write
            # happens below, outside the lock.
            blind_log = False
            if (self.log_blind_backlog and is_gt06 and is_dup
                    and not stopped and not idle and not skip_log and not pos_array
                    and self.daily_logger and lat and lon):
                lag = recv_time - ts
                seen = self.recent_logged_ts.setdefault(sailor_id, set())
                if (self.blind_backlog_min_lag <= lag <= self.blind_backlog_max_lag
                        and ts not in seen):
                    blind_log = True
                    self._note_logged_ts(sailor_id, ts)

        # If stopped=True, clear any assist request
        if stopped:
            assist = False

        # Format output
        dup_marker = (" [BLIND-LOG]" if blind_log else " [DUP]") if is_dup else ""
        assist_marker = " *** ASSIST REQUESTED ***" if assist else ""
        stopped_marker = " [STOPPED]" if stopped else ""
        bat_str = f"{battery}%" if battery >= 0 else "?"
        if battery_voltage is not None:
            bat_str += f"/{battery_voltage:.3f}V"
        if charging:
            bat_str += "+"
        sig_str = f"{signal}/4" if signal >= 0 else "?"
        flg_parts = []
        if flags.get("ps"):
            flg_parts.append("PS")
        if not flags.get("bo"):
            flg_parts.append("!BO")
        flg_str = f" [{','.join(flg_parts)}]" if flg_parts else ""
        hac_str = f" hac={horizontal_accuracy:.0f}m" if horizontal_accuracy is not None else ""
        local_time = datetime.fromtimestamp(recv_time).strftime("%Y-%m-%d %H:%M:%S")

        log_line = (
            f"{local_time} [{sailor_id}] "
            f"pos={format_position(lat, lon)}{hac_str} "
            f"spd={speed:.1f}kn hdg={heading:03d}° "
            f"bat={bat_str} sig={sig_str}{flg_str} "
            f"ver={version} "
            f"time={format_timestamp(ts)} "
            f"[{source}] "
            f"ip={src_ip}"
            f"{dup_marker}{assist_marker}{stopped_marker}"
        )
        print(log_line)

        if stopped:
            log(f"[{sailor_id}] Tracking stopped by user")

        if assist:
            log("!" * 60)
            log(f"!!! SAILOR {sailor_id} REQUESTING ASSISTANCE !!!")
            log(f"!!! Position: {format_position(lat, lon)}")
            log("!" * 60)

        # Update current positions (only if not a duplicate, but always update if stopped)
        if not is_dup or stopped:
            with self._lock:
                pos_data = {
                    "id": sailor_id,
                    "lat": lat,
                    "lon": lon,
                    "spd": speed,
                    "hdg": heading,
                    "ast": assist,
                    "bat": battery,
                    "sig": signal,
                    "role": role,
                    "ver": version,
                    "flg": flags,
                    "ts": ts,
                    "last_seen": recv_time,
                    "last_seen_iso": datetime.fromtimestamp(recv_time).isoformat(),
                    "src_ip": src_ip
                }
                if sq > 0:
                    pos_data["sq"] = sq
                if did:
                    pos_data["did"] = did
                if charging is not None:
                    pos_data["chg"] = charging
                if battery_voltage is not None:
                    pos_data["bat_v"] = battery_voltage
                if battery_drain_rate is not None:
                    pos_data["bdr"] = battery_drain_rate
                if heart_rate is not None and heart_rate > 0:
                    pos_data["hr"] = heart_rate
                if os_version:
                    pos_data["os"] = os_version
                if horizontal_accuracy is not None:
                    pos_data["hac"] = horizontal_accuracy
                if nsats is not None:
                    pos_data["nsats"] = nsats
                if stopped:
                    pos_data["stopped"] = True
                # Keep an explicit per-unit start (set_idle) across restarts.
                existing = self.current_positions.get(sailor_id) or {}
                if existing.get("idle") is False and "idle_set_at" in existing:
                    pos_data["idle"] = False
                    pos_data["idle_set_at"] = existing["idle_set_at"]
                self.current_positions[sailor_id] = pos_data

                # Update position tail (last 20 seconds of positions)
                if sailor_id not in self.position_tails:
                    self.position_tails[sailor_id] = []
                tail = self.position_tails[sailor_id]
                # In 1Hz mode, add all positions from the array
                if pos_array and isinstance(pos_array, list) and len(pos_array) > 0:
                    for pos_entry in pos_array:
                        if len(pos_entry) >= 3:
                            tail.append([pos_entry[0], pos_entry[1], pos_entry[2]])
                else:
                    # Standard mode - just add current position
                    tail.append([ts, lat, lon])
                # Remove positions older than TAIL_DURATION_SECONDS
                cutoff_ts = ts - self.TAIL_DURATION_SECONDS
                while tail and tail[0][0] < cutoff_ts:
                    tail.pop(0)

            # Write current positions file
            if self.positions_file:
                write_current_positions(self.current_positions, self.positions_file, user_overrides, self.position_tails)

            # Write to daily track log (unless skip_log is True, e.g., for batch entries)
            if self.daily_logger and not skip_log:
                self.daily_logger.write(self._build_track_entry(
                    sailor_id, ts, recv_time, lat, lon, speed, heading, assist,
                    battery, signal, role, version, flags, did, charging,
                    battery_voltage, battery_drain_rate, heart_rate, os_version,
                    horizontal_accuracy, nsats, user_overrides))

        elif blind_log:
            # GT06 blind-buffer backlog fix: fill the recorded track only. The live
            # marker, tail and dedup high-water are deliberately left untouched so the
            # map never regresses (ts was already reserved under the lock above).
            self.daily_logger.write(self._build_track_entry(
                sailor_id, ts, recv_time, lat, lon, speed, heading, assist,
                battery, signal, role, version, flags, did, charging,
                battery_voltage, battery_drain_rate, heart_rate, os_version,
                horizontal_accuracy, nsats, user_overrides))

        return not is_dup

    def _note_logged_ts(self, sailor_id, ts):
        """Record a GPS-ts written to the daily jsonl, for blind-backlog dedup.
        Caller must hold self._lock. Pruned to the max-lag window."""
        seen = self.recent_logged_ts.setdefault(sailor_id, set())
        seen.add(ts)
        if len(seen) > 4000:
            cutoff = ts - self.blind_backlog_max_lag
            self.recent_logged_ts[sailor_id] = {t for t in seen if t >= cutoff}

    def _build_track_entry(self, sailor_id, ts, recv_time, lat, lon, speed, heading,
                           assist, battery, signal, role, version, flags, did,
                           charging, battery_voltage, battery_drain_rate, heart_rate,
                           os_version, horizontal_accuracy, nsats, user_overrides):
        """Build one daily-jsonl track record (single-fix form)."""
        track_entry = {
            "id": sailor_id,
            "ts": ts,
            "recv_ts": recv_time,
            "lat": lat,
            "lon": lon,
            "spd": speed,
            "hdg": heading,
            "ast": assist,
            "bat": battery,
            "sig": signal,
            "role": _log_role(user_overrides, sailor_id, did, role),
            "ver": version,
            "flg": flags
        }
        if did:
            track_entry["did"] = did
        if charging is not None:
            track_entry["chg"] = charging
        if battery_voltage is not None:
            track_entry["bat_v"] = battery_voltage
        if battery_drain_rate is not None:
            track_entry["bdr"] = battery_drain_rate
        if heart_rate is not None and heart_rate > 0:
            track_entry["hr"] = heart_rate
        if os_version:
            track_entry["os"] = os_version
        if horizontal_accuracy is not None:
            track_entry["hac"] = horizontal_accuracy
        if nsats is not None:
            track_entry["nsats"] = nsats
        # displayid: per-event override name, else the gt06_users default
        override = get_user_override(user_overrides, sailor_id, did)
        dispname = (override or {}).get('name') or _gt06_user_defaults.get(sailor_id, {}).get('name')
        if dispname:
            track_entry["displayid"] = dispname
        return track_entry


class EventTracker:
    """Per-event tracker wrapping PositionTracker, DailyLogger, and user overrides."""

    def __init__(self, eid: int, data_dir: Path, event_config: dict):
        self.eid = eid
        self.data_dir = data_dir
        self.event_config = event_config
        self.positions_file = data_dir / "current_positions.json"
        self.course_file = data_dir / "course.json"
        self.users_file = data_dir / "users.json"
        self.courses_file = data_dir / "courses.json"
        # recycle bin for named courses, outside the public web tree
        self.deleted_courses_file = private_bin_path(data_dir, eid)
        self.log_dir = data_dir / "logs"

        # Ensure directories exist
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # a recycle bin left public by an earlier version moves out of the web tree now
        try:
            with course_lock(eid):
                migrate_public_bin(self)
        except Exception as e:
            log(f"[EVENT {eid}] Could not move the recycle bin out of the public data dir: {e}")

        # Create daily logger with event timezone
        event_tz = event_config.get('timezone', 'Australia/Sydney')
        self.daily_logger = DailyLogger(self.log_dir, event_tz)

        # Load user overrides
        self.user_overrides = load_user_overrides(self.users_file)

        # Create position tracker
        self.position_tracker = PositionTracker(self.positions_file, self.daily_logger)

        # Ensure current_positions.json exists
        if not self.positions_file.exists():
            write_current_positions({}, self.positions_file, self.user_overrides)

        log(f"[EVENT {eid}] Initialized tracker for '{event_config.get('name', 'Unnamed')}'")

    def process_position(self, sailor_id: str, lat: float, lon: float, speed: float,
                         heading: int, ts: int, assist: bool, battery: int, signal: int,
                         role: str, version: str, flags: dict, src_ip: str, source: str = "UDP",
                         battery_drain_rate: float | None = None, heart_rate: int | None = None,
                         os_version: str | None = None, horizontal_accuracy: float | None = None,
                         nsats: int | None = None,
                         skip_log: bool = False, pos_array: list | None = None,
                         stopped: bool = False, idle: bool = False,
                         charging: bool | None = None, sq: int = 0,
                         did: str | None = None,
                         battery_voltage: float | None = None) -> bool:
        """Process a position update for this event."""
        recv_time = time.time()

        # Idle packets skip batch logging entirely
        if idle:
            return self.position_tracker.process_position(
                sailor_id=sailor_id, lat=lat, lon=lon, speed=speed,
                heading=heading, ts=ts, assist=assist, battery=battery,
                signal=signal, role=role, version=version, flags=flags,
                src_ip=src_ip, source=f"[E{self.eid}]{source}",
                os_version=os_version, idle=True,
                user_overrides=self.user_overrides,
                charging=charging, sq=sq, did=did,
                battery_voltage=battery_voltage
            )

        # If 1Hz array format, log as single entry with pos array (more compact)
        has_batch = pos_array and isinstance(pos_array, list) and len(pos_array) > 1
        if has_batch and self.daily_logger:
            track_entry = {
                "id": sailor_id,
                "ts": ts,
                "recv_ts": recv_time,
                "pos": pos_array,
                "spd": speed,
                "hdg": heading,
                "ast": assist,
                "bat": battery,
                "sig": signal,
                "role": _log_role(self.user_overrides, sailor_id, did, role),
                "ver": version,
                "flg": flags
            }
            if did:
                track_entry["did"] = did
            if charging is not None:
                track_entry["chg"] = charging
            if battery_voltage is not None:
                track_entry["bat_v"] = battery_voltage
            if battery_drain_rate is not None:
                track_entry["bdr"] = battery_drain_rate
            if heart_rate is not None and heart_rate > 0:
                track_entry["hr"] = heart_rate
            if os_version:
                track_entry["os"] = os_version
            if horizontal_accuracy is not None:
                track_entry["hac"] = horizontal_accuracy
            if nsats is not None:
                track_entry["nsats"] = nsats
            # Add displayid: per-event override name, else the gt06_users default
            override = get_user_override(self.user_overrides, sailor_id, did)
            dispname = (override or {}).get('name') or _gt06_user_defaults.get(sailor_id, {}).get('name')
            if dispname:
                track_entry["displayid"] = dispname
            self.daily_logger.write(track_entry)

        # Process through position tracker
        result = self.position_tracker.process_position(
            sailor_id=sailor_id,
            lat=lat,
            lon=lon,
            speed=speed,
            heading=heading,
            ts=ts,
            assist=assist,
            battery=battery,
            signal=signal,
            role=role,
            version=version,
            flags=flags,
            src_ip=src_ip,
            source=f"[E{self.eid}]{source}",
            battery_drain_rate=battery_drain_rate,
            heart_rate=heart_rate,
            os_version=os_version,
            horizontal_accuracy=horizontal_accuracy,
            nsats=nsats,
            skip_log=has_batch or skip_log,
            stopped=stopped,
            pos_array=pos_array,
            user_overrides=self.user_overrides,
            charging=charging,
            sq=sq,
            did=did,
            battery_voltage=battery_voltage
        )

        # No write here — PositionTracker.process_position() already writes
        # current_positions.json on the active / idle / no-gps paths with
        # the user_overrides we passed in above. Writing again would double
        # the per-packet serialization cost on the GT06 hot path; matters
        # at 200+ trackers.
        return result

    def clear_tracks(self):
        """Clear tracks for this event (rotates log file)."""
        if self.daily_logger:
            self.daily_logger.clear_today()
        if self.positions_file and self.positions_file.exists():
            self.positions_file.unlink()
        self.position_tracker.clear()
        # Recreate empty positions file
        write_current_positions({}, self.positions_file, self.user_overrides)
        log(f"[EVENT {self.eid}] Tracks cleared")

    def clear_positions_only(self):
        """Clear yesterday's position data without losing operator-intent state.

        Used by midnight auto-clear. Drops the position (lat/lon/spd/hdg/ts)
        so the map starts fresh, but preserves per-sailor sleep/idle/stopped
        flags (and identifying metadata like did/role/bat) so trackers in
        overnight SLEEP don't silently revert to race-day idle the moment
        the day rolls over. Mirrors the field-preservation pattern used by
        PositionTracker._load_from_file across server restarts.

        last_seen/last_seen_iso (the contact time, not position data) are kept
        so the WebUI shows "last seen Nh ago" for a stopped/offline stub. Without
        them the stub has no timestamp and timeAgo() renders "NaNh ago" (or, once
        a restart turns the absent field into 0, "494614h ago").
        """
        # Preserved per-sailor fields — operator intent + identity + contact
        # time, no position data. Must stay in sync with _load_from_file at line
        # ~988 so restart and midnight-clear behave identically.
        keep_keys = ("id", "did", "role", "name", "displayid", "bat", "sig",
                     "idle", "stopped", "idle_set_at", "sleep", "sleep_until", "chg", "bat_v",
                     "last_seen", "last_seen_iso")
        pt = self.position_tracker
        with pt._lock:
            stubs = {}
            for sailor_id, pos in pt.current_positions.items():
                stub = {k: pos[k] for k in keep_keys if k in pos}
                # Ensure 'id' is always present so downstream code (e.g.
                # WebUI's sidebar) doesn't need to special-case stubs.
                stub.setdefault("id", sailor_id)
                stubs[sailor_id] = stub
            pt.current_positions.clear()
            pt.current_positions.update(stubs)
            pt.last_timestamp.clear()
            pt.last_sq.clear()
            pt.position_tails.clear()
            pt.recent_logged_ts.clear()
        if self.positions_file:
            write_current_positions(pt.current_positions, self.positions_file,
                                    self.user_overrides)
        kept = sum(1 for s in stubs.values() if s.get("sleep") or s.get("idle"))
        log(f"[EVENT {self.eid}] Positions cleared (midnight auto-clear); "
            f"preserved operator-intent stubs for {len(stubs)} sailors "
            f"({kept} with sleep/idle flag set)")

    def close(self):
        """Clean up resources."""
        if self.daily_logger:
            self.daily_logger.close()


# Global references for HTTP handler to access
# Multi-event mode globals
_event_manager: EventManager | None = None
_event_trackers: dict[int, EventTracker] = {}  # eid -> EventTracker
_event_trackers_lock = threading.Lock()

_gt06_listener: "GT06Listener | None" = None
_protocol_listeners: list = []  # all protocol listeners (GT06, JT808, etc.)

# Pending commands: {event_id}:{user_id} -> (cmd, queued_time, expiry_seconds)
# Only one pending command per client. New commands overwrite previous.
# Commands: "stop", "cancel_assist", "start", "shutdown"
_pending_commands: dict[str, tuple[str, float, float]] = {}
_CMD_EXPIRY = {
    "stop": 30.0,
    "cancel_assist": 30.0,
    "start": 90.0,
    "shutdown": 90.0,
}

# Last known UDP address for proactive command sending: "{eid}:{sailor_id}" -> (ip, port)
_client_addrs: dict[str, tuple[str, int]] = {}

# UDP socket reference so HTTP handler threads can send proactive commands
_udp_sock: socket.socket | None = None

# Simulator globals
_active_simulations: dict[int, dict] = {}  # eid -> {thread, stop_event, config, start_time, status}
_simulations_lock = threading.Lock()
_server_port: int | None = None

# ---- SimBase SIM management (proxied for the manager web UI) ----
SIMBASE_BASE_URL = 'https://api.simbase.com/v2'
SIMBASE_CACHE_TTL = 60.0
SIMBASE_WORKERS = 4  # higher trips the API rate limit
SIMBASE_RETRIES = 5
_simbase_api_key: str | None = None  # resolved at startup; None = feature off
_simbase_cache: dict = {"ts": 0.0, "sims": []}
_simbase_lock = threading.Lock()


def resolve_simbase_api_key(settings_key=None) -> str | None:
    """SimBase key: settings.json -> SIMBASE_API_KEY env -> ~/.simbase.key."""
    if settings_key:
        return str(settings_key).strip()
    key = os.environ.get('SIMBASE_API_KEY')
    if key:
        return key.strip()
    try:
        with open(os.path.expanduser('~/.simbase.key')) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _simbase_request(method: str, path: str, body: dict | None = None) -> dict:
    """SimBase API call with backoff on 429/5xx (honours Retry-After)."""
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(SIMBASE_RETRIES):
        req = urllib.request.Request(SIMBASE_BASE_URL + path, data=data, method=method, headers={
            'Authorization': f'Bearer {_simbase_api_key}',
            'Content-Type': 'application/json',
        })
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and attempt < SIMBASE_RETRIES - 1:
                try:
                    delay = float(e.headers.get('Retry-After'))
                except (TypeError, ValueError):
                    delay = 2 ** attempt
                time.sleep(delay)
                continue
            raise
    raise RuntimeError("unreachable")


def _simbase_fetch_sims() -> list:
    """Fetch all SIMs, then per-SIM detail for session/carrier info."""
    sims = []
    cursor = None
    while True:
        q = {'limit': 100}
        if cursor:
            q['cursor'] = cursor
        data = _simbase_request('GET', '/simcards?' + urlencode(q))
        page = data.get('data', data.get('simcards', []))
        if not isinstance(page, list):
            break
        sims.extend(page)
        if not data.get('has_more', data.get('hasMore', False)):
            break
        cursor = data.get('cursor', data.get('nextCursor'))
        if not cursor:
            break

    def detail(s):
        d = _simbase_request('GET', f"/simcards/{s['iccid']}")
        conn = d.get('connection') or {}
        return {
            'iccid': d.get('iccid') or s.get('iccid'),
            'name': d.get('name') or '',
            'state': d.get('state', d.get('status', 'unknown')),
            'online': d.get('session_status') == 'in_session',
            'msisdn': d.get('msisdn') or '',
            'imei': d.get('imei') or '',
            'carrier': conn.get('carrier') or '',
            'tags': d.get('tags') or [],
        }

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=SIMBASE_WORKERS) as pool:
        return list(pool.map(detail, sims))


def simbase_get_sims(force_refresh: bool = False) -> list:
    """Cached SIM list; a full fetch is ~40 API calls so cache for a minute."""
    with _simbase_lock:
        if (not force_refresh and _simbase_cache["sims"]
                and time.time() - _simbase_cache["ts"] < SIMBASE_CACHE_TTL):
            return _simbase_cache["sims"]
        sims = _simbase_fetch_sims()
        try:
            _simbase_cache["balance"] = _simbase_request('GET', '/account/balance')
        except Exception as e:
            log(f"[SIMBASE] balance fetch failed: {e}")
            _simbase_cache["balance"] = None
        _simbase_cache["sims"] = sims
        _simbase_cache["ts"] = time.time()
        return sims


def simbase_invalidate_cache() -> None:
    with _simbase_lock:
        _simbase_cache["ts"] = 0.0


def simbase_set_state(iccid: str, state: str) -> None:
    _simbase_request('POST', f'/simcards/{iccid}/state', {'state': state})


def _run_simulator_thread(eid: int, config: dict, stop_event: "threading.Event",
                          course_file: str, tracker_pwd: str, udp_port: int,
                          speedup_ref: list | None = None):
    """Thread wrapper for running a simulation for an event.

    Dispatches on config['device_type']:
      - 'phone' (default): UDP JSON packets via test_client.run_simulation.
      - 'gt06': GT06 binary frames over TCP via gt06_device_sim.run_gt06_simulation.
        Uses the local GT06 listener's port — refuses to start if --gt06-port
        wasn't configured on the server.
    """

    def status_cb(status):
        with _simulations_lock:
            if eid in _active_simulations:
                _active_simulations[eid]['status'] = status

    device_type = config.get('device_type', 'phone')
    log(f"[EVENT {eid}] Simulator starting ({device_type}): {config}")
    try:
        if device_type == 'gt06':
            if _gt06_listener is None:
                log(f"[EVENT {eid}] Simulator error: GT06 listener not running "
                    f"(start the server with --gt06-port to use this device type)")
                return
            from gt06_device_sim import run_gt06_simulation
            result = run_gt06_simulation(
                host="127.0.0.1", gt06_port=_gt06_listener.port, eid=eid,
                num_sailors=config.get('num_sailors', 5),
                num_support=config.get('num_support', 1),
                wind_direction=config.get('wind_direction'),
                avg_speed=config.get('speed', 12.0),
                num_laps=config.get('laps', 0),
                max_duration=config.get('max_duration', 3600),
                course_file=course_file,
                stop_event=stop_event,
                status_callback=status_cb,
                speedup=config.get('speedup', 1.0),
                start_at_start=config.get('start_at_start', True),
                speedup_ref=speedup_ref,
            )
        else:
            from test_client import run_simulation
            result = run_simulation(
                host="127.0.0.1", port=udp_port, eid=eid,
                num_sailors=config.get('num_sailors', 5),
                num_support=config.get('num_support', 1),
                num_spectators=0,
                wind_direction=config.get('wind_direction'),
                avg_speed=config.get('speed', 12.0),
                num_laps=config.get('laps', 0),
                delay=10.0,
                max_duration=config.get('max_duration', 3600),
                password=tracker_pwd,
                course_file=course_file,
                stop_event=stop_event,
                status_callback=status_cb,
                speedup=config.get('speedup', 1.0),
                start_at_start=config.get('start_at_start', True),
                speedup_ref=speedup_ref,
            )
        log(f"[EVENT {eid}] Simulator finished: {result}")
    except Exception as e:
        log(f"[EVENT {eid}] Simulator error: {e}")


def queue_pending_command(key: str, cmd: str):
    """Queue a pending command for a client. Overwrites any existing command."""
    _pending_commands[key] = (cmd, time.time(), _CMD_EXPIRY[cmd])


def send_proactive_command(key: str, cmd: str):
    """Best-effort proactive send of a command to a client's last known UDP address.

    Sends {"ack": 0, "ts": <now>, "cmd": "<cmd>", "proactive": true} to the client.
    Uses ack: 0 as a sentinel (no real ACK uses seq 0).
    Does NOT consume the pending command - it stays in _pending_commands for the normal ACK path.
    """
    if _udp_sock is None:
        return
    addr = _client_addrs.get(key)
    if addr is None:
        return
    try:
        proactive_pkt = json.dumps({
            "ack": 0,
            "ts": int(time.time()),
            "cmd": cmd,
            "proactive": True
        }).encode("utf-8")
        _udp_sock.sendto(proactive_pkt, addr)
        log(f"[UDP] Proactive {cmd} sent to {key} at {addr}")
    except Exception as e:
        log(f"[UDP] Proactive send failed for {key}: {e}")

# Rate limiting for password guessing protection
# Maps (IP, sailor_id) -> timestamp of last failed auth attempt
# Using (IP, sailor_id) tuple so one misconfigured tracker doesn't block
# all trackers sharing the same public IP (e.g. behind cellular NAT)
_failed_auth_times: dict[tuple[str, str], float] = {}
_RATE_LIMIT_SECONDS = 5.0


_code_limiter = signon.CodeLimiter()
SIGNON_PUBLIC_HOST = 'wstracker.org'     # sign-on links and posters
# new sailors added from one address (not a kiosk): a code holder can't flood the list
_register_limiter = signon.CodeLimiter(limit=20, window=3600.0)
_kiosk_register_limiter = signon.CodeLimiter(limit=60, window=3600.0)


def is_rate_limited(ip: str, sailor_id: str = "__admin__") -> bool:
    """Check if an (IP, sailor_id) pair is rate limited due to recent failed auth."""
    if ip == "127.0.0.1":
        return False
    key = (ip, sailor_id)
    if key in _failed_auth_times:
        elapsed = time.time() - _failed_auth_times[key]
        if elapsed < _RATE_LIMIT_SECONDS:
            return True
    return False


def record_failed_auth(ip: str, sailor_id: str = "__admin__"):
    """Record a failed authentication attempt for rate limiting."""
    _failed_auth_times[(ip, sailor_id)] = time.time()


_timezone_apply_lock = threading.Lock()


def apply_event_timezone(eid: int, tz: str):
    """An event's timezone changed: its track log follows. One at a time, with the event's
    timezone as it is now (not as passed), so two changes close together can't end up applied
    in the wrong order."""
    with _timezone_apply_lock:
        event = _event_manager.get_event(eid)
        if not event:
            return
        with _event_trackers_lock:
            tracker = _event_trackers.get(eid)
        if tracker and str(tracker.daily_logger.tz) != event['timezone']:
            tracker.daily_logger.set_timezone(event['timezone'])


def get_event_tracker(eid: int) -> EventTracker | None:
    """Get or create an EventTracker for the given event ID."""
    global _event_trackers

    if not _event_manager.get_event(eid):
        return None

    with _event_trackers_lock:
        if eid not in _event_trackers:
            # read inside the lock: a timezone change applied meanwhile finds this tracker
            event = _event_manager.get_event(eid)
            if not event:
                return None
            data_dir = _event_manager.get_event_data_dir(eid)
            _event_trackers[eid] = EventTracker(eid, data_dir, event)
        return _event_trackers[eid]


def set_user_sleep_flag(eid: int, user_id: str, sleep: bool) -> bool:
    """Set or clear the per-sailor SLEEP flag in current_positions.json.

    Runs regardless of whether the tracker is currently connected to any
    listener. This is what makes /admin/sleep show "SLEEP" immediately
    in the WebUI for an offline tracker (V667 idle TCP often dies
    between wake cycles), and what stores sleep_until so the next reconnect's
    login handler picks overnight (MODE5) until the morning wake.

    Returns True if the user existed and was updated, False otherwise.
    """
    tracker = get_event_tracker(eid)
    if not tracker:
        return False
    pt = tracker.position_tracker
    with pt._lock:
        existing = pt.current_positions.get(user_id)
        if existing is None:
            return False
        if sleep:
            existing["sleep"] = True
            existing["idle"] = True
            existing["stopped"] = True
            # A manual sleep forces overnight until the next morning wake, then
            # expires so the unit rejoins the schedule (vs the old sticky flag).
            existing["sleep_until"] = event_next_window_end(eid)
        else:
            existing.pop("sleep", None)
            existing.pop("sleep_until", None)
    if pt.positions_file:
        write_current_positions(pt.current_positions, pt.positions_file,
                                tracker.user_overrides, pt.position_tails)
    return True


def load_user_overrides(users_file: Path) -> dict[str, dict]:
    """Load user overrides from JSON file."""
    if users_file and users_file.exists():
        try:
            with open(users_file, 'r') as f:
                data = json.load(f)
                return data.get('users', {})
        except Exception as e:
            log(f"Warning: Could not load users file: {e}")
    return {}


def save_user_overrides(users_file: Path, overrides: dict[str, dict]):
    """Save user overrides to JSON file."""
    if not users_file:
        return
    output = {
        "updated": time.time(),
        "updated_iso": datetime.now().isoformat(),
        "users": overrides
    }
    tmp_file = users_file.with_suffix('.tmp')
    with open(tmp_file, 'w') as f:
        json.dump(output, f, indent=2)
    tmp_file.rename(users_file)
    log(f"[ADMIN] Saved user overrides: {len(overrides)} users")


def _gt06_users_path() -> Path | None:
    """Path to the global GT06 default name/hide store (html/gt06_users.json)."""
    return (_static_dir / "gt06_users.json") if _static_dir else None


def load_gt06_user_defaults() -> dict[str, dict]:
    """Load the global GT06 default name/hide store — a fallback for per-event
    users.json, keyed by sailor_id -> {name?, hidden?}. Returns {} if absent."""
    p = _gt06_users_path()
    if p and p.exists():
        try:
            with open(p) as f:
                return json.load(f).get('users', {}) or {}
        except Exception as e:
            log(f"Warning: could not load gt06_users.json: {e}")
    return {}


def load_races(data_dir: Path) -> tuple[int, list]:
    """Load races from results.jsonl. Returns (next_id, races_list)."""
    races_file = data_dir / "results.jsonl"
    if not races_file.exists():
        return 1, []
    try:
        with open(races_file, 'r') as f:
            lines = f.read().strip().split('\n')
        if not lines or not lines[0]:
            return 1, []
        header = json.loads(lines[0])
        next_id = header.get('next_id', 1)
        races = []
        for line in lines[1:]:
            if line.strip():
                races.append(json.loads(line))
        return next_id, races
    except Exception as e:
        log(f"Error loading races from {races_file}: {e}")
        return 1, []


def save_races(data_dir: Path, next_id: int, races: list):
    """Save races to results.jsonl atomically."""
    races_file = data_dir / "results.jsonl"
    tmp_file = races_file.with_suffix('.tmp')
    with open(tmp_file, 'w') as f:
        f.write(json.dumps({"next_id": next_id}) + '\n')
        for race in races:
            f.write(json.dumps(race) + '\n')
    tmp_file.rename(races_file)


def get_user_override(user_overrides: dict, sailor_id: str, did: str | None = None) -> dict | None:
    """Look up user override: check did:XXX first, then sailor_id."""
    if not user_overrides:
        return None
    if did:
        override = user_overrides.get(f"did:{did}")
        if override:
            return override
    return user_overrides.get(sailor_id)


def _effective_role(user_overrides: dict, sailor_id: str, pos: dict) -> str:
    """Return effective role for a position, considering admin overrides."""
    override = get_user_override(user_overrides, sailor_id, pos.get('did'))
    if override and 'role' in override:
        return override['role']
    return pos.get('role', 'sailor')


def _log_role(user_overrides: dict, sailor_id: str, did: str | None, role: str) -> str:
    """Effective role for a track-log entry (admin override wins)."""
    return _effective_role(user_overrides, sailor_id, {'did': did, 'role': role})


def _resolve_did_overrides(user_overrides: dict, current_positions: dict) -> dict:
    """Resolve did:XXX keys to current sailor_ids for the API response.

    The WebUI always works with sailor_ids, so we translate did:XXX entries
    back to their current sailor_id using the live positions map.
    """
    if not user_overrides:
        return {}
    # Build reverse map: did -> current sailor_id
    did_to_id = {}
    for sid, pos in current_positions.items():
        did = pos.get("did")
        if did:
            did_to_id[did] = sid

    resolved = {}
    for key, override in user_overrides.items():
        if key.startswith("did:"):
            did = key[4:]
            sailor_id = did_to_id.get(did) or override.get("_last_id")
            if sailor_id:
                # Strip internal _last_id from the response
                clean = {k: v for k, v in override.items() if k != "_last_id"}
                resolved[sailor_id] = clean
            # else: orphaned did entry, skip
        else:
            resolved[key] = override
    return resolved


_static_dir: Path | None = None
# Global GT06 default name/hide store (html/gt06_users.json), a fallback for per-event
# users.json: sailor_id -> {name?, hidden?}. Loaded at startup, hot-reloaded on edit.
_gt06_user_defaults: dict[str, dict] = {}

def send_confirmation_email(to_email: str, code: str, event_name: str = "", confirm_url: str = "") -> bool:
    """Send a registration confirmation email with the 6-digit code.

    Uses local sendmail (postfix) to send from {eventname}@wstracker.org.
    Returns True if sent successfully, False otherwise.
    """
    import subprocess
    from email.mime.text import MIMEText

    # Build from address: EventName@wstracker.org (strip spaces)
    if event_name:
        from_local = re.sub(r'[^a-zA-Z0-9_-]', '', event_name.replace(' ', ''))
        from_addr = f"{from_local}@wstracker.org"
    else:
        from_addr = "noreply@wstracker.org"

    subject = f"{event_name or 'Windsurfer Tracker'} - Registration Confirmation"
    if confirm_url:
        body = (
            f"Click below to confirm your registration:\n\n"
            f"    {confirm_url}\n\n"
            f"— {event_name or 'Windsurfer Tracker'}"
        )
    else:
        body = (
            f"Your registration confirmation code is:\n\n"
            f"    {code}\n\n"
            f"Enter this code on the registration page to confirm your entry.\n\n"
            f"— {event_name or 'Windsurfer Tracker'}"
        )
    msg = MIMEText(body)
    msg['Subject'] = subject
    msg['From'] = f"{event_name or 'Windsurfer Tracker'} <{from_addr}>"
    msg['To'] = to_email

    try:
        proc = subprocess.run(
            ['/usr/sbin/sendmail', '-t', '-f', from_addr],
            input=msg.as_string().encode('utf-8'),
            capture_output=True, timeout=10
        )
        if proc.returncode == 0:
            log(f"[REGISTRATION] Confirmation email sent to {to_email} from {from_addr}")
            return True
        else:
            log(f"[REGISTRATION] sendmail failed (rc={proc.returncode}): {proc.stderr.decode()}")
            return False
    except FileNotFoundError:
        log(f"[REGISTRATION] sendmail not found. Confirmation code for {to_email}: {code}")
        return True
    except Exception as e:
        log(f"[REGISTRATION] Failed to send email to {to_email}: {e}")
        return False


def send_admin_registration_notify(admin_emails: str, entry: dict, event_name: str = "") -> bool:
    """Notify event admins of a new registration.

    admin_emails is a comma-separated string of email addresses.
    """
    import subprocess
    from email.mime.text import MIMEText

    targets = [e.strip() for e in admin_emails.split(',') if e.strip()]
    if not targets:
        return False

    if event_name:
        from_local = re.sub(r'[^a-zA-Z0-9_-]', '', event_name.replace(' ', ''))
        from_addr = f"{from_local}@wstracker.org"
    else:
        from_addr = "noreply@wstracker.org"

    name = entry.get('name', '?')
    email = entry.get('email', '?')
    sail = entry.get('sail_number', '')
    wcaa = entry.get('wcaa', '')
    club = entry.get('club', '')
    phone = entry.get('phone', '')
    days = entry.get('days', '')

    subject = f"{event_name or 'Windsurfer Tracker'} - New registration: {name}"
    lines = [f"New registration for {event_name or 'event'}:", ""]
    lines.append(f"  Name:        {name}")
    lines.append(f"  Email:       {email}")
    if phone:
        lines.append(f"  Phone:       {phone}")
    if sail:
        lines.append(f"  Sail Number: {sail}")
    if wcaa:
        lines.append(f"  WCAA Number: {wcaa}")
    if club:
        lines.append(f"  Club:        {club}")
    if days:
        lines.append(f"  Days:        {days}")
    lines.append("")
    lines.append("They have been sent a confirmation email.")
    lines.append(f"\n— {event_name or 'Windsurfer Tracker'}")
    body = '\n'.join(lines)

    msg = MIMEText(body)
    msg['Subject'] = subject
    msg['From'] = f"{event_name or 'Windsurfer Tracker'} <{from_addr}>"
    msg['To'] = ', '.join(targets)

    try:
        proc = subprocess.run(
            ['/usr/sbin/sendmail', '-t', '-f', from_addr],
            input=msg.as_string().encode('utf-8'),
            capture_output=True, timeout=10
        )
        if proc.returncode == 0:
            log(f"[REGISTRATION] Admin notification sent to {targets} for {email}")
            return True
        else:
            log(f"[REGISTRATION] Admin notify sendmail failed (rc={proc.returncode}): {proc.stderr.decode()}")
            return False
    except FileNotFoundError:
        log(f"[REGISTRATION] sendmail not found. Admin notification skipped for {email}")
        return True
    except Exception as e:
        log(f"[REGISTRATION] Failed to notify admins for {email}: {e}")
        return False


def update_postfix_virtual_aliases():
    """Regenerate /etc/postfix/virtual from event admin_emails and reload postfix.

    Creates entries like: CapitalCup2026@wstracker.org -> admin1@x.com, admin2@y.com
    Also maintains the static admin@wstracker.org forwarding.
    """
    import subprocess

    if not _event_manager:
        return

    lines = [
        "# Auto-generated by tracker_server.py — do not edit manually",
        "# Static aliases",
        "admin@wstracker.org tridge60@gmail.com",
        "",
        "# Event-specific forwarding",
    ]

    for eid, event in _event_manager.events.items():
        admin_emails = event.get('admin_emails', '')
        event_name = event.get('name', '')
        if not admin_emails or not event_name:
            continue
        # Build local part: strip non-alphanumeric
        local_part = re.sub(r'[^a-zA-Z0-9_-]', '', event_name.replace(' ', ''))
        if not local_part:
            continue
        # admin_emails is comma-separated
        targets = ', '.join(e.strip() for e in admin_emails.split(',') if e.strip())
        if targets:
            lines.append(f"{local_part}@wstracker.org {targets}")

    virtual_content = '\n'.join(lines) + '\n'

    try:
        virtual_path = Path('/etc/postfix/virtual')
        virtual_path.write_text(virtual_content)
        subprocess.run(['/usr/sbin/postmap', '/etc/postfix/virtual'],
                       capture_output=True, timeout=10)
        subprocess.run(['/usr/sbin/postfix', 'reload'],
                       capture_output=True, timeout=10)
        log(f"[EMAIL] Updated postfix virtual aliases ({len(lines) - 5} event entries)")
    except FileNotFoundError:
        log("[EMAIL] postfix not installed, skipping virtual alias update")
    except Exception as e:
        log(f"[EMAIL] Failed to update postfix virtual aliases: {e}")


def parse_gpx_to_entries(gpx_content: str, name: str) -> list[dict]:
    """Parse GPX XML content into JSONL track entries.

    Returns a list of entry dicts sorted by timestamp.
    """
    import xml.etree.ElementTree as ET

    entries = []
    root = ET.fromstring(gpx_content)

    # Handle GPX namespace (1.0 and 1.1)
    ns = ''
    if root.tag.startswith('{'):
        ns = root.tag.split('}')[0] + '}'

    sailor_id = f"{name}(GPX)"

    for trk in root.iter(f'{ns}trk'):
        for trkseg in trk.iter(f'{ns}trkseg'):
            for trkpt in trkseg.iter(f'{ns}trkpt'):
                lat = float(trkpt.get('lat'))
                lon = float(trkpt.get('lon'))

                # Parse time
                time_el = trkpt.find(f'{ns}time')
                if time_el is None or not time_el.text:
                    continue
                time_str = time_el.text.strip()
                # Handle Z suffix for UTC
                if time_str.endswith('Z'):
                    time_str = time_str[:-1] + '+00:00'
                dt = datetime.fromisoformat(time_str)
                unix_ts = int(dt.timestamp())

                # Parse optional speed (m/s -> knots)
                speed = 0.0
                speed_el = trkpt.find(f'{ns}speed')
                if speed_el is not None and speed_el.text:
                    speed = float(speed_el.text) / 0.514444

                # Parse optional course/heading
                heading = 0
                course_el = trkpt.find(f'{ns}course')
                if course_el is not None and course_el.text:
                    heading = int(float(course_el.text))

                entries.append({
                    "id": sailor_id,
                    "ts": unix_ts,
                    "recv_ts": unix_ts,
                    "lat": round(lat, 6),
                    "lon": round(lon, 6),
                    "spd": round(speed, 1),
                    "hdg": heading,
                    "ast": False,
                    "bat": -1,
                    "sig": -1,
                    "role": "sailor",
                    "ver": "gpx-upload",
                    "displayid": name,
                    "src": "gpx"
                })

    entries.sort(key=lambda e: e['ts'])
    return entries


def parse_fit_to_entries(fit_content: bytes, name: str) -> list[dict]:
    """Parse FIT binary content into JSONL track entries.

    Returns a list of entry dicts sorted by timestamp.
    Requires the fitparse library.
    """
    import fitparse

    entries = []
    fitfile = fitparse.FitFile(fit_content)
    sailor_id = f"{name}(FIT)"

    # Semicircles to degrees: degrees = semicircles * (180 / 2^31)
    SEMI_TO_DEG = 180.0 / (2 ** 31)

    for record in fitfile.get_messages('record'):
        lat_semi = record.get_value('position_lat')
        lon_semi = record.get_value('position_long')
        ts = record.get_value('timestamp')

        if lat_semi is None or lon_semi is None or ts is None:
            continue

        lat = lat_semi * SEMI_TO_DEG
        lon = lon_semi * SEMI_TO_DEG

        # FIT timestamps are naive UTC datetimes
        unix_ts = int(ts.replace(tzinfo=timezone.utc).timestamp())

        # Speed: m/s -> knots
        speed = 0.0
        spd_val = record.get_value('enhanced_speed') or record.get_value('speed')
        if spd_val is not None:
            speed = spd_val / 0.514444

        entry = {
            "id": sailor_id,
            "ts": unix_ts,
            "recv_ts": unix_ts,
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "spd": round(speed, 1),
            "hdg": 0,
            "ast": False,
            "bat": -1,
            "sig": -1,
            "role": "sailor",
            "ver": "fit-upload",
            "displayid": name,
            "src": "fit"
        }

        hr = record.get_value('heart_rate')
        if hr is not None and hr > 0:
            entry["hr"] = int(hr)

        entries.append(entry)

    entries.sort(key=lambda e: e['ts'])
    return entries


class AdminHTTPHandler(BaseHTTPRequestHandler):
    """HTTP handler for admin API endpoints and optional static file serving."""
    
    def log_message(self, format, *args):
        """Override to prefix with [HTTP] (routine request logging; off by default)."""
        if LOG_HTTP:
            log(f"[HTTP] {args[0]}")
    
    def _send_json(self, data: dict | list, status: int = 200,
                   extra_headers: dict | None = None):
        """Send JSON response. extra_headers is for per-endpoint additions such as
        Cache-Control: no-store on responses that carry device configuration."""
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'X-Admin-Password, X-Manager-Password, Content-Type')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, PATCH, DELETE, OPTIONS')
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode('utf-8'))
    
    def _send_file(self, filepath: Path, content_type: str):
        """Send a static file with Last-Modified header and If-Modified-Since support."""
        try:
            stat_info = filepath.stat()
            last_modified = email.utils.formatdate(stat_info.st_mtime, usegmt=True)

            # Check If-Modified-Since header for conditional GET
            ims = self.headers.get('If-Modified-Since')
            if ims:
                try:
                    ims_time = email.utils.parsedate_to_datetime(ims)
                    file_time = datetime.fromtimestamp(stat_info.st_mtime, tz=timezone.utc)
                    if file_time <= ims_time:
                        self.send_response(304)
                        self.end_headers()
                        return
                except (ValueError, TypeError):
                    pass  # Invalid date format, proceed with full response

            with open(filepath, 'rb') as f:
                content = f.read()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', len(content))
            self.send_header('Last-Modified', last_modified)
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(content)
        except FileNotFoundError:
            self._send_json({"error": "Not found"}, 404)
    
    def _get_client_ip(self) -> str:
        """Client IP address. Behind the local web server (a loopback peer) it is the
        last X-Forwarded-For entry, the address that server saw; earlier entries come
        from the client and can't be trusted."""
        peer = self.client_address[0]
        xff = self.headers.get('X-Forwarded-For', '')
        if xff and peer in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            last = xff.split(',')[-1].strip()
            if last:
                return last
        return peer

    # ---- event sign-on / sign-off (see signon.py) ----

    def _signon_store(self, eid: int):
        d = _private_dir(private_event_dir(_event_manager.get_event_data_dir(eid), eid))
        st = signon.get_store(d / 'signon.db')
        try:
            st.sync_shared()
        except Exception as e:      # a bad shared file must not stop sign-on
            log(f"[EVENT {eid}] Sign-on shared list sync failed: {e!r}")
        return st

    def _signon_link(self, eid: int, event: dict, code: str) -> str:
        """The event's sign-on link (for sharing and the poster's QR code)."""
        # the public site (a request's own host only when testing locally): a printed
        # poster must never point somewhere a request's headers chose
        host = (self.headers.get('Host') or '').strip()
        if re.fullmatch(r'(127\.0\.0\.1|localhost)(:\d{1,5})?', host):
            scheme = 'http'
        else:
            scheme, host = 'https', SIGNON_PUBLIC_HOST
        slug = event.get('slug')
        if slug:
            return f"{scheme}://{host}/{slug}/signon.html?code={code}"
        return f"{scheme}://{host}/signon.html?eid={eid}&code={code}"

    def _signon_send(self, data, status: int = 200):
        self._send_json(data, status, {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})

    def _signon_csv(self, text: str, filename: str):
        body = text.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/csv; charset=utf-8')
        self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _signon_json_body(self):
        """The JSON body of a sign-on change: JSON content type, and from this site
        when a browser says where it came from."""
        if not self.headers.get('Content-Type', '').split(';')[0].strip().lower() == 'application/json':
            self._signon_send({"error": "JSON content type required"}, 415)
            return None
        origin = self.headers.get('Origin')
        if origin and origin != 'null' and urlparse(origin).netloc != self.headers.get('Host', ''):
            self._signon_send({"error": "Cross-site request refused"}, 403)
            return None
        return self._read_json_object(max_bytes=8 * 1024 * 1024)     # a sailors CSV can be a few MB

    def _handle_signon(self, method: str, eid: int, event: dict, subpath: str):
        """/api/event/<eid>/signon...: public (with the session code) and admin routes"""
        try:
            self._handle_signon_inner(method, eid, event, subpath)
        except signon.SignonError as e:
            self._signon_send({**e.data, "error": str(e)}, e.status)
        except Exception as e:
            log(f"[EVENT {eid}] Sign-on {method} {subpath} failed: {e!r}")
            self._signon_send({"error": "Server error, try again"}, 500)

    def _handle_signon_inner(self, method: str, eid: int, event: dict, subpath: str):
        parts = subpath.strip('/').split('/')[1:]     # after 'signon'
        sid_ok = lambda x: re.fullmatch(r'[a-z0-9-]{1,40}', x or '') is not None
        id_ok = lambda x: re.fullmatch(r'[A-Za-z0-9_-]{1,24}', x or '') is not None

        if parts[:1] == ['admin']:
            # contact details are behind this: never with an empty event password
            if self._auth_blocked():
                return self._signon_send({"error": "Too many tries, wait a few seconds"}, 429)
            if not event.get('admin_password') or not self._check_event_admin_auth(eid):
                self._signon_send({"error": "Unauthorized"}, 401)
                return
            st = self._signon_store(eid)
            a = parts[1:]
            tzname = event.get('timezone', 'Australia/Sydney')
            if method == 'GET':
                if a == ['sailors']:
                    return self._signon_send(st.sailors())
                if a == ['poster.pdf']:
                    code = st.code()
                    body = signon_poster.poster_pdf(event.get('name') or 'Event', self._signon_link(eid, event, code), code)
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/pdf')
                    self.send_header('Content-Disposition', 'attachment; filename="signon-poster.pdf"')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if a == ['sessions']:
                    code = st.code()
                    return self._signon_send({"sessions": st.admin_sessions(), "code": code,
                                              "link": self._signon_link(eid, event, code),
                                              "enabled": event.get('enable_signon') is True,
                                              "timezone": tzname, "defaults": signon.PERIOD_DEFAULTS})
                if a == ['kiosks']:
                    return self._signon_send({"kiosks": st.kiosks()})
                if a == ['finish']:
                    return self._signon_send(st.finish_list())
                if a == ['template.csv']:
                    return self._signon_csv(signon.TEMPLATE_CSV, 'sailors-template.csv')
                if len(a) == 3 and a[0] == 's' and sid_ok(a[1]):
                    if a[2] == 'board':
                        return self._signon_send(st.board(a[1]))
                    if a[2] == 'actions':
                        return self._signon_send({"actions": st.actions(a[1]), "log": st.session_log(a[1])})
                    if a[2] == 'export.csv':
                        return self._signon_csv(st.export_csv(a[1]), f'signon-{a[1]}.csv')
                return self._signon_send({"error": "Not found"}, 404)
            if method != 'POST':
                return self._signon_send({"error": "Method not allowed"}, 405)
            data = self._signon_json_body()
            if data is None:
                return
            if a == ['sailors', 'import']:
                text = data.get('csv')
                if not isinstance(text, str):
                    raise signon.SignonError("csv text required")
                lid = data.get('list_id')
                if lid is not None and (not isinstance(lid, str) or not id_ok(lid)):
                    raise signon.SignonError("bad list id")
                mapping = data.get('mapping')
                r = st.import_csv(text, list_id=lid, list_name=data.get('list_name') or '',
                                  filename=str(data.get('filename') or ''),
                                  mapping=mapping if isinstance(mapping, dict) else None,
                                  commit=data.get('commit') is True, revision=data.get('revision'),
                                  decisions=data.get('decisions') if isinstance(data.get('decisions'), dict) else {},
                                  withdraw_missing=data.get('withdraw_missing') is True)
                if data.get('commit') is True:
                    log(f"[EVENT {eid}] Sign-on sailors imported: {r}")
                return self._signon_send(r)
            if len(a) == 3 and a[0] == 'lists' and id_ok(a[1]) and a[2] in ('update', 'delete'):
                if a[2] == 'update':
                    return self._signon_send(st.update_list(a[1], {k: data[k] for k in ('name', 'enabled') if k in data}))
                r = st.delete_list(a[1])
                log(f"[EVENT {eid}] Sign-on list {r['deleted']!r} deleted ({r['sailors']} sailors)")
                return self._signon_send(r)
            if a == ['sailors', 'save']:
                return self._signon_send(st.save_sailor(data))
            if a == ['sailors', 'purge-contacts']:
                n = st.purge_contacts()
                log(f"[EVENT {eid}] Sign-on contact details deleted for {n} sailors")
                return self._signon_send({"purged": n})
            if a == ['kiosks', 'create']:
                k = st.create_kiosk(data.get('name', ''))
                log(f"[EVENT {eid}] Sign-on kiosk {k['id']} {k['name']!r} created")
                return self._signon_send(k)
            if len(a) == 3 and a[0] == 'kiosks' and a[2] == 'revoke' and id_ok(a[1]):
                st.revoke_kiosk(a[1])
                log(f"[EVENT {eid}] Sign-on kiosk {a[1]} revoked")
                return self._signon_send({"revoked": a[1]})
            if a == ['code']:
                code = st.set_code(data.get('code'))
                log(f"[EVENT {eid}] Sign-on code changed")
                return self._signon_send({"code": code, "link": self._signon_link(eid, event, code)})
            if a == ['sessions', 'create']:
                s = st.create_session(data, tzname)
                log(f"[EVENT {eid}] Sign-on session {s['sid']} created")
                return self._signon_send(s)
            if len(a) == 3 and a[0] == 's' and sid_ok(a[1]):
                sid, op = a[1], a[2]
                if op == 'update':
                    return self._signon_send(st.update_session(sid, data))
                if op in ('archive', 'unarchive'):
                    r = st.archive_session(sid, op == 'archive', data.get('reason', ''))
                    log(f"[EVENT {eid}] Sign-on session {sid} {op}d {data.get('reason', '')!r}")
                    return self._signon_send(r)
                if op == 'delete':
                    st.delete_session(sid)
                    return self._signon_send({"deleted": sid})
                if op == 'action':
                    sailor = data.get('sailor_id')
                    if not isinstance(sailor, str) or not id_ok(sailor):
                        raise signon.SignonError("sailor_id required")
                    r = st.act(sid, sailor, str(data.get('action', '')), 'admin',
                               reason=data.get('reason', ''), ip=self._get_client_ip(),
                               ua=self.headers.get('User-Agent', ''), sail_number=data.get('sail_number', ''))
                    return self._signon_send(r)
            return self._signon_send({"error": "Not found"}, 404)

        # public: needs sign-on switched on for the event
        if event.get('enable_signon') is not True or event.get('archived'):
            return self._signon_send({"error": "Sign-on is not available for this event"}, 404)
        st = self._signon_store(eid)
        if not parts and method == 'GET':
            # status only (no code): what the sign-on page and event home show
            return self._signon_send(st.status() | {"timezone": event.get('timezone', 'Australia/Sydney')})
        ip = self._get_client_ip()
        bucket = signon.ip_bucket(ip)
        kiosk = None
        if self.headers.get('X-Signon-Kiosk'):
            # a kiosk key is far too long to guess, so it isn't rate limited (bad ones
            # can't lock out the club's kiosks); wrong keys are refused and logged
            kiosk = st.check_kiosk(self.headers.get('X-Signon-Kiosk'))
            if not kiosk:
                if not _code_limiter.blocked(f"kiosk/{bucket}"):    # logged, but not every one of a flood
                    log(f"[EVENT {eid}] Wrong sign-on kiosk key from {ip}")
                _code_limiter.fail(f"kiosk/{bucket}")
                raise signon.SignonError("This kiosk link is not valid (revoked?)", 403)
        else:
            lkey = f"{eid}/{bucket}"
            if _code_limiter.blocked(lkey):
                return self._signon_send({"error": "Too many wrong codes, try again in a few minutes"}, 429)
            try:
                st.check_code(self.headers.get('X-Signon-Code', ''))
            except signon.SignonError as e:
                if e.status == 403:
                    _code_limiter.fail(lkey)
                    log(f"[EVENT {eid}] Wrong sign-on code from {ip}")
                raise
        if method == 'GET' and parts == ['roster']:
            return self._signon_send(st.page_roster())
        if method == 'GET' and len(parts) == 2 and parts[0] == 'sailor' and id_ok(parts[1]):
            return self._signon_send(st.page_sailor(parts[1]))
        if method == 'POST' and parts == ['action']:
            data = self._signon_json_body()
            if data is None:
                return
            sailor = data.get('sailor_id')
            if not isinstance(sailor, str) or not id_ok(sailor):
                raise signon.SignonError("sailor_id required")
            # the device id comes from the phone; a kiosk is named by the server
            device = f"kiosk:{kiosk['id']}" if kiosk else str(data.get('device', '')).replace('kiosk:', '')
            r = st.page_act(sailor, str(data.get('action', '')), request_id=data.get('request_id'), device=device,
                            ip=ip, ua=self.headers.get('User-Agent', ''), sail_number=data.get('sail_number', ''))
            if not r['repeated']:
                log(f"[EVENT {eid}] Sign-on: {sailor} {r['state']}{' late' if r['late'] else ''} "
                    f"({', '.join(x['label'] for x in r['sessions'])}) from {ip}")
            return self._signon_send(r)
        if method == 'POST' and parts == ['register']:
            data = self._signon_json_body()
            if data is None:
                return
            # new sailors per address an hour (a kiosk: per kiosk, more); counted only
            # when one is added, so a resend always gets its answer
            lim, rkey = (_kiosk_register_limiter, f"{eid}/{kiosk['id']}") if kiosk else (_register_limiter, f"{eid}/{bucket}")
            def allow_new():
                return lim.take(rkey)
            allow_new.undo = lambda: lim.untake(rkey)
            r = st.register(data, confirm_new=data.get('confirm_new') is True, allow_new=allow_new,
                            kiosk_id=kiosk['id'] if kiosk else None)
            if not r['repeated']:
                log(f"[EVENT {eid}] Sign-on: new sailor {r['sailor']['id']} added from {ip}")
            return self._signon_send(r)
        return self._signon_send({"error": "Not found"}, 404)

    def _auth_blocked(self) -> bool:
        """In the brief block after a wrong admin/manager password from this address."""
        return is_rate_limited(self._get_client_ip())

    def _check_manager_auth(self) -> bool:
        """Check manager password from header with rate limiting."""
        client_ip = self._get_client_ip()

        if is_rate_limited(client_ip):
            log(f"[HTTP] Manager auth rate-limited for {client_ip}")
            return False

        password = self.headers.get('X-Manager-Password', '')
        if password != _event_manager.manager_password:
            record_failed_auth(client_ip)
            log(f"[HTTP] Manager auth failed from {client_ip}")
            return False
        return True

    def _check_event_admin_auth(self, eid: int) -> bool:
        """Check per-event admin password from header with rate limiting."""
        client_ip = self._get_client_ip()

        if is_rate_limited(client_ip):
            log(f"[HTTP] Event {eid} admin auth rate-limited for {client_ip}")
            return False

        event = _event_manager.get_event(eid)
        if not event:
            log(f"[HTTP] Event {eid} not found")
            return False

        if not event.get('admin_password'):
            return False        # an event without an admin password has no admin
        password = self.headers.get('X-Admin-Password', '')
        if password != event['admin_password']:
            record_failed_auth(client_ip)
            log(f"[HTTP] Event {eid} admin auth failed from {client_ip}")
            return False
        return True

    def _read_json_object(self, max_bytes: int = 512 * 1024):
        """JSON object request body, or None after sending an error response."""
        try:
            length = int(self.headers.get('Content-Length', 0))
        except ValueError:
            length = -1
        if length < 0 or length > max_bytes:
            self._send_json({"error": "Payload too large" if length > 0 else "Bad Content-Length"},
                            413 if length > 0 else 400)
            return None
        try:
            data = json.loads(self.rfile.read(length).decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            self._send_json({"error": "Invalid JSON"}, 400)
            return None
        if not isinstance(data, dict):
            self._send_json({"error": "JSON object required"}, 400)
            return None
        return data

    def _edit_log_summary(self, eid: int, log_file: str, edit) -> None:
        """Locked read-modify-write of log_file's entry in its day summary.
        edit(entry) returns (error, status) to refuse, or None to save.
        Responds with the updated summary."""
        m = LOG_FILE_RE.match(log_file or '')
        if not m:
            self._send_json({"error": "Invalid log file format"}, 400)
            return
        tracker = get_event_tracker(eid)
        if not tracker:
            self._send_json({"error": "Could not get event tracker"}, 500)
            return
        summary_file = tracker.log_dir / f"{m.group(1)}_summary.json"
        try:
            with summary_lock(summary_file):
                if not summary_file.exists():
                    self._send_json({"error": "Summary file not found"}, 404)
                    return
                summary = load_json_file(summary_file, {})
                entry = next((e for e in summary.get('logs', []) if e.get('file') == log_file), None)
                if entry is None:
                    self._send_json({"error": f"Log {log_file} not found in summary"}, 404)
                    return
                err = edit(entry)
                if err:
                    self._send_json({"error": err[0]}, err[1])
                    return
                save_json_atomic(summary_file, summary)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)
            return
        self._send_json(summary)

    SUBLOG_NAME_MAX = 100

    @classmethod
    def _sublog_name(cls, name):
        """A race name trimmed, or None if empty, too long or holding control characters"""
        name = name.strip() if isinstance(name, str) else ''
        if not name or len(name) > cls.SUBLOG_NAME_MAX or any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in name):
            return None
        return name

    @staticmethod
    def _sublog_taken(entry: dict, name: str, start_ts, end_ts, skip=None) -> bool:
        """Another sublog of this log has the same start, end and name (the identity
        pages use for a race)"""
        return any(i != skip and sl.get('name') == name and sl.get('start_ts') == start_ts
                   and sl.get('end_ts') == end_ts for i, sl in enumerate(entry.get('sublogs') or []))

    @staticmethod
    def _sublog_at(entry: dict, index: int, start_ts, data: dict | None = None):
        """(sublog, None) or (None, (error, status)). start_ts, and end_ts/name if sent
        in data, must match, so an index shifted by a concurrent add/delete is refused
        (two races may share a start time)."""
        sublogs = entry.get('sublogs') or []
        if not 0 <= index < len(sublogs):
            return None, ("Sublog index out of range", 400)
        sl = sublogs[index]
        expect = {'start_ts': start_ts}
        for k in ('end_ts', 'name'):
            if data and k in data:
                expect[k] = data[k]
        if any(v is not None and sl.get(k) != v for k, v in expect.items()):
            return None, ("Sublog has changed, reload and try again", 409)
        return sl, None

    def do_OPTIONS(self):
        """Handle CORS preflight."""
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'X-Admin-Password, X-Manager-Password, Content-Type')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, PATCH, DELETE, OPTIONS')
        self.end_headers()
    
    def do_GET(self):
        """Handle GET requests."""
        path = urlparse(self.path).path
        
        if path == '/api/events':
            # Return list of active events (public endpoint)
            self._send_json({"events": _event_manager.get_public_events()})

        elif path == '/api/manage/events':
            # Return full event list with details (manager only; the login check, so 429
            # during the brief block after a wrong try)
            if self._auth_blocked():
                self._send_json({"error": "Too many tries, wait a few seconds"}, 429)
                return
            if not self._check_manager_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
            self._send_json({"events": _event_manager.get_all_events()})

        elif path == '/api/manage/gt06/trackers':
            # GT06 device inventory for the manager device-management page.
            if not self._check_manager_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
            if _gt06_listener is None:
                self._send_json({"trackers": [], "gt06_running": False})
                return
            trackers = _gt06_listener.get_device_inventory()
            for t in trackers:   # merge the global default name/hide (gt06_users.json)
                d = _gt06_user_defaults.get(t.get('sailor_id')) or {}
                t['name'] = d.get('name', '')
                t['hidden'] = bool(d.get('hidden'))
            self._send_json({
                "trackers": trackers,
                "gt06_running": True,
                "events": _event_manager.get_all_events() if _event_manager else [],
            })

        elif re.match(r'^/api/manage/gt06/tracker/[^/]+/params$', path):
            # Typed parameter view for the Params tab. Allowlisted fields only —
            # never raw device replies, which can carry credentials (PWPPP in the
            # APN reply, TERIID in its ack).
            if not self._check_manager_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
            if _gt06_listener is None:
                self._send_json({"error": "GT06 listener not running"}, 503)
                return
            from urllib.parse import unquote as _unq
            imei = _unq(path.split('/')[-2])
            self._send_json(_gt06_listener.params_get(imei),
                            extra_headers={'Cache-Control': 'no-store'})

        elif path == '/api/manage/gt06/config':
            # Editable GT06 config (overnight mode/interval + global sleep
            # schedule) for the management UI. Hot-applied on POST, no restart.
            if not self._check_manager_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
            if _gt06_listener is None:
                self._send_json({"gt06_running": False})
                return
            self._send_json({
                "gt06_running": True,
                "config": _gt06_listener.gt06_config,
                "events": _event_manager.get_all_events() if _event_manager else [],
            })

        elif path == '/api/manage/simbase/sims':
            # SimBase SIM inventory for the manager SIM-management page.
            if not self._check_manager_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
            if not _simbase_api_key:
                self._send_json({"configured": False, "sims": []})
                return
            force = parse_qs(urlparse(self.path).query).get('refresh', ['0'])[0] == '1'
            try:
                sims = simbase_get_sims(force_refresh=force)
            except Exception as e:
                log(f"[SIMBASE] fetch failed: {e}")
                self._send_json({"error": f"SimBase API error: {e}"}, 502)
                return
            self._send_json({"configured": True, "sims": sims,
                             "balance": _simbase_cache.get("balance"),
                             "fetched_at": int(_simbase_cache["ts"])})

        elif path.startswith('/api/event/'):
            # Per-event API endpoints
            self._handle_event_get(path)
            return

        elif _static_dir:
            # Serve static files
            if path == '/' or path == '':
                path = '/index.html'
            # /<slug>/... is /... for an event's URL slug (as Apache does from slugs.map)
            m = re.match(r'^/([a-z][a-z0-9-]*)(/.*)?$', path)
            if m and _event_manager and _event_manager.slug_eid(m.group(1)) is not None:
                if not m.group(2) or m.group(2) == '/':
                    self.send_response(302)
                    qs = urlparse(self.path).query
                    self.send_header('Location', f"/{m.group(1)}/home.html" + (f"?{qs}" if qs else ''))
                    self.end_headers()
                    return
                path = m.group(2)
            
            # Security: prevent directory traversal. Use path-ancestor
            # containment (Path.relative_to) rather than string-prefix match,
            # which would let a sibling like /srv/web-backup pass when
            # _static_dir is /srv/web.
            try:
                filepath = (_static_dir / path.lstrip('/')).resolve()
                filepath.relative_to(_static_dir.resolve())
            except ValueError:
                self._send_json({"error": "Forbidden"}, 403)
                return
            except Exception:
                self._send_json({"error": "Bad request"}, 400)
                return
            
            # Directory index: serve index.html if path is a directory
            if filepath.is_dir():
                index_file = filepath / 'index.html'
                if index_file.exists():
                    filepath = index_file
                else:
                    self._send_json({"error": "Not found"}, 404)
                    return

            # private files that an earlier version left in event dirs are never served
            if REGISTRATION_FILE_RE.match(filepath.name):
                self._send_json({"error": "Not found"}, 404)
                return

            if filepath.exists() and filepath.is_file():
                # Determine content type
                ext = filepath.suffix.lower()
                content_types = {
                    '.html': 'text/html',
                    '.css': 'text/css',
                    '.js': 'application/javascript',
                    '.json': 'application/json',
                    '.jsonl': 'application/jsonlines',
                    '.gz': 'application/gzip',
                    '.png': 'image/png',
                    '.jpg': 'image/jpeg',
                    '.jpeg': 'image/jpeg',
                    '.svg': 'image/svg+xml',
                    '.ico': 'image/x-icon',
                    '.plist': 'text/xml',
                    '.ipa': 'application/octet-stream',
                }
                content_type = content_types.get(ext, 'application/octet-stream')
                self._send_file(filepath, content_type)
            else:
                self._send_json({"error": "Not found"}, 404)
        else:
            self._send_json({"error": "Not found"}, 404)

    def _parse_event_path(self, path: str) -> tuple[int | None, str]:
        """Parse /api/event/{eid}/... path. Returns (eid, remaining_path) or (None, '') on error."""
        # Pattern: /api/event/{eid}/...
        match = re.match(r'^/api/event/(\d+)(/.*)?$', path)
        if not match:
            return None, ''
        eid = int(match.group(1))
        remaining = match.group(2) or ''
        return eid, remaining

    def _handle_event_get(self, path: str):
        """Handle GET requests for per-event endpoints."""
        eid, subpath = self._parse_event_path(path)
        if eid is None:
            self._send_json({"error": "Invalid event path"}, 400)
            return

        # Check if event exists
        event = _event_manager.get_event(eid)
        if not event:
            self._send_json({"error": f"Event {eid} not found"}, 404)
            return

        if subpath == '/signon' or subpath.startswith('/signon/'):
            self._handle_signon('GET', eid, event, subpath)
            return

        if subpath == '/course':
            # Return course for this event (public)
            tracker = get_event_tracker(eid)
            if tracker and tracker.course_file.exists():
                try:
                    with open(tracker.course_file, 'r') as f:
                        course = json.load(f)
                    self._send_json(course)
                except Exception as e:
                    self._send_json({"error": str(e)}, 500)
            else:
                self._send_json({"course": None})

        elif subpath == '/course-at':
            # The live course in effect at ?ts= (public): Review's planned course for a
            # race. By time, as a summary's course filename goes stale once course.json
            # is rotated by a later save.
            try:
                ts = float(parse_qs(urlparse(self.path).query).get('ts', [''])[0])
                if not math.isfinite(ts):
                    raise ValueError
            except ValueError:
                self._send_json({"error": "ts required"}, 400)
                return
            tracker = get_event_tracker(eid)
            course = None
            if tracker:
                with course_lock(eid):
                    found = find_applicable_course(tracker.data_dir, ts)
                    if found:
                        try:
                            with open(tracker.data_dir / found[0], 'r') as f:
                                course = json.load(f)
                        except (OSError, ValueError):
                            course = None
            self._send_json({"course": course if isinstance(course, dict) else None})

        elif subpath == '/courses':
            # Return all named courses for this event (public)
            tracker = get_event_tracker(eid)
            if tracker and tracker.courses_file.exists():
                try:
                    with open(tracker.courses_file, 'r') as f:
                        courses = json.load(f)
                    self._send_json({"courses": courses})
                except Exception as e:
                    self._send_json({"error": str(e)}, 500)
            else:
                self._send_json({"courses": {}})

        elif subpath == '/auth/check':
            # Check admin password for this event (429 during the brief block after a
            # wrong try, so a page can wait instead of calling a right password wrong)
            if self._auth_blocked():
                self._send_json({"authenticated": False, "error": "Too many tries, wait a few seconds"}, 429)
            elif self._check_event_admin_auth(eid):
                self._send_json({"authenticated": True})
            else:
                self._send_json({"authenticated": False}, 401)

        elif subpath == '/admin/settings':
            # Event Settings (home.html): the settings used, the manager's, the event admin's
            if self._auth_blocked():
                self._send_json({"error": "Too many tries, wait a few seconds"}, 429)
            elif not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
            else:
                view = _event_manager.admin_settings(eid)
                self._send_json(view if view else {"error": "Event not found"}, 200 if view else 404,
                                extra_headers=SETTINGS_HEADERS)

        elif subpath == '/users':
            # Return user overrides for this event (admin only)
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            tracker = get_event_tracker(eid)
            if tracker:
                resolved = _resolve_did_overrides(tracker.user_overrides,
                                                  tracker.position_tracker.current_positions)
                self._send_json({"users": resolved})
            else:
                self._send_json({"users": {}})

        elif subpath == '/search':
            # Search across all summary files for this event (public)
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            query = query_params.get('q', [''])[0].strip().lower()

            if not query or len(query) < 2:
                self._send_json({"error": "Query parameter 'q' required (min 2 chars)"}, 400)
                return

            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": f"Event {eid} not found"}, 404)
                return

            # Load user overrides for display names
            user_overrides = tracker.user_overrides or {}

            # Hidden logs/sublogs only for admins (no header: skip the check so
            # anonymous searches don't count as failed auth)
            show_hidden = bool(self.headers.get('X-Admin-Password')) and self._check_event_admin_auth(eid)

            results = []
            # Scan all summary files
            if tracker.log_dir.exists():
                for summary_file in sorted(tracker.log_dir.glob('*_summary.json'), reverse=True):
                    try:
                        with open(summary_file, 'r') as f:
                            summary = json.load(f)
                        date = summary.get('date', summary_file.stem.replace('_summary', ''))

                        logs = summary.get('logs', [])
                        for log_idx, log in enumerate(logs):
                            if log.get('hidden') and not show_hidden:
                                continue
                            # Named sublogs (race markers), e.g. "Marathon"
                            for sub_idx, sublog in enumerate(log.get('sublogs', []) or []):
                                if sublog.get('hidden') and not show_hidden:
                                    continue
                                sub_name = str(sublog.get('name', ''))
                                if query in sub_name.lower():
                                    s_ts = sublog.get('start_ts', 0)
                                    e_ts = sublog.get('end_ts', 0)
                                    results.append({
                                        'type': 'sublog',
                                        'date': date,
                                        'log_file': log.get('file', ''),
                                        'log_num': len(logs) - log_idx,  # logs are start_ts-descending
                                        'sublog_index': sub_idx,
                                        'name': sub_name,
                                        'start_ts': s_ts,
                                        'end_ts': e_ts,
                                        'duration_secs': e_ts - s_ts if e_ts > s_ts else 0
                                    })
                            for key, sailor_data in log.get('sailors', {}).items():
                                # Get the original tracker ID and displayid from summary
                                # In new format: sailor_data has 'id' (original tracker ID) and optionally 'displayid'
                                # In old format: key is the sailor_id
                                original_id = sailor_data.get('id', key)
                                displayid = sailor_data.get('displayid', '')

                                # Get display name from user overrides (fallback for old summaries)
                                search_override = get_user_override(user_overrides, original_id)
                                override_name = search_override.get('name', '') if search_override else ''

                                # The display name is: displayid (from log) > override name > key
                                display_name = displayid or override_name or key

                                # Match against key (which may be displayid or id), original id, and display name
                                if (query in key.lower() or
                                    query in original_id.lower() or
                                    query in display_name.lower()):
                                    start_ts = sailor_data.get('first_ts', log.get('start_ts', 0))
                                    end_ts = sailor_data.get('last_ts', log.get('end_ts', 0))
                                    results.append({
                                        'date': date,
                                        'log_file': log.get('file', ''),
                                        'sailor_id': original_id,  # Original tracker ID
                                        'key': key,  # The key used in userData (displayid or original id)
                                        'name': display_name,
                                        'start_ts': start_ts,
                                        'end_ts': end_ts,
                                        'duration_secs': end_ts - start_ts if end_ts > start_ts else 0
                                    })
                    except Exception as e:
                        log(f"[WARN] Error reading summary {summary_file}: {e}")
                        continue

            self._send_json({"results": results})

        elif subpath == '/info':
            # Return custom event info (or default from events.json)
            tracker = get_event_tracker(eid)
            info_file = tracker.data_dir / 'info.json' if tracker else None

            # Try to load custom info.json
            if info_file and info_file.exists():
                try:
                    with open(info_file, 'r') as f:
                        data = json.load(f)
                    self._send_json({"info": data.get('info', ''), "source": "custom"})
                    return
                except Exception as e:
                    log(f"[WARN] Error reading info.json for event {eid}: {e}")

            # Fall back to event description from events.json
            if _event_manager:
                event = _event_manager.get_event(eid)
                if event and event.get('description'):
                    self._send_json({"info": event['description'], "source": "default"})
                    return

            self._send_json({"info": "", "source": "default"})

        elif subpath.startswith('/admin/gt06-cmd/'):
            # Send an arbitrary command to a GT06 device (for testing)
            # URL: /api/event/{eid}/admin/gt06-cmd/{user_id}?cmd=FIND%23
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/gt06-cmd/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return
            params = parse_qs(urlparse(self.path).query)
            cmd_str = params.get("cmd", [None])[0]
            if not cmd_str:
                self._send_json({"error": "cmd parameter required"}, 400)
                return
            if _gt06_listener:
                sent = _gt06_listener.send_command_to(eid, user_id, cmd_str)
                if sent:
                    self._send_json({"success": True, "user_id": user_id, "cmd": cmd_str})
                else:
                    self._send_json({"error": f"GT06 device {user_id} not connected"}, 404)
            else:
                self._send_json({"error": "GT06 listener not running"}, 404)

        elif subpath.startswith('/admin/jt808-cmd/'):
            # Send a command to a JT808 device
            # URL: /api/event/{eid}/admin/jt808-cmd/{user_id}?cmd=query-params
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/jt808-cmd/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return
            params = parse_qs(urlparse(self.path).query)
            cmd_str = params.get("cmd", [None])[0]
            if not cmd_str:
                self._send_json({"error": "cmd parameter required"}, 400)
                return
            for listener in _protocol_listeners:
                if isinstance(listener, JT808Listener):
                    sent = listener.send_command_to(eid, user_id, cmd_str)
                    if sent:
                        self._send_json({"success": True, "user_id": user_id, "cmd": cmd_str})
                        return
            self._send_json({"error": f"JT808 device {user_id} not connected"}, 404)

        elif subpath == '/races':
            # Return all races for this event (public)
            tracker = get_event_tracker(eid)
            if tracker:
                next_id, races = load_races(tracker.data_dir)
                self._send_json({"races": races})
            else:
                self._send_json({"races": []})

        elif subpath == '/admin/deleted-courses':
            # Recycle bin of deleted named courses, newest first (admin only)
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            tracker = get_event_tracker(eid)
            try:
                if tracker:
                    with course_lock(eid):
                        deleted = load_deleted_courses(tracker)
                else:
                    deleted = []
                self._send_json({"deleted": sorted(deleted, key=lambda e: e.get('deleted', 0), reverse=True)})
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath == '/admin/course-history':
            # Earlier versions of the live course (admin only)
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            tracker = get_event_tracker(eid)
            self._send_json({"history": course_history(tracker.data_dir) if tracker else []})

        elif subpath == '/admin/state':
            # Return event-scope tracking state (admin only)
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            state = _event_manager.get_event_state(eid) if _event_manager else "idle"
            self._send_json({"event_id": eid, "state": state})

        elif subpath == '/admin/simulator/status':
            # Return simulator status (admin only)
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            with _simulations_lock:
                sim = _active_simulations.get(eid)
                if sim:
                    if sim['thread'].is_alive():
                        status = dict(sim['status'])
                        status['running'] = True
                        status['config'] = sim['config']
                        status['elapsed_s'] = time.time() - sim['start_time']
                        self._send_json(status)
                    else:
                        # Thread died — clean up
                        del _active_simulations[eid]
                        self._send_json({"running": False})
                else:
                    self._send_json({"running": False})

        elif subpath == '/registrations':
            # Return confirmed registrations (public — limited fields)
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"registrations": []})
                return
            reg_file = registrations_file(tracker)
            registrations = []
            if reg_file.exists():
                with open(reg_file, 'r') as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if entry.get('confirmed'):
                            registrations.append({
                                'name': entry.get('name', ''),
                                'sail_number': entry.get('sail_number', ''),
                                'wcaa': entry.get('wcaa', ''),
                                'club': entry.get('club', ''),
                                'gender': entry.get('gender', ''),
                                'days': entry.get('days', ''),
                            })
            self._send_json({"registrations": registrations})

        elif subpath == '/registrations/full':
            # Return all registrations with full details (admin only; 429 during the brief
            # block after a wrong password)
            if self._auth_blocked():
                self._send_json({"error": "Too many tries, wait a few seconds"}, 429)
                return
            if not self._check_event_admin_auth(eid):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"registrations": []})
                return
            reg_file = registrations_file(tracker)
            registrations = []
            if reg_file.exists():
                with open(reg_file, 'r') as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        # Strip internal code field from response
                        entry.pop('code', None)
                        registrations.append(entry)
            self._send_json({"registrations": registrations})

        else:
            self._send_json({"error": "Not found"}, 404)

    @staticmethod
    def _compress_log_files(log_dir: Path, filenames: list[str]):
        """Compress JSONL log files to .gz for efficient serving.

        The .gz files keep their natural mtime (time of compression) so
        browser If-Modified-Since caching detects new uploads correctly.
        """
        import gzip
        for fname in filenames:
            log_file = log_dir / fname
            if not log_file.exists():
                continue
            gz_file = log_file.with_suffix('.jsonl.gz')
            tmp_gz = gz_file.parent / f"{gz_file.name}.tmp"
            with open(log_file, 'rb') as f_in:
                with gzip.open(tmp_gz, 'wb') as f_out:
                    f_out.write(f_in.read())
            tmp_gz.rename(gz_file)

    def _handle_track_upload(self, eid: int, event: dict):
        """Handle GPX track file upload with tracker password auth."""
        from collections import defaultdict

        client_ip = self._get_client_ip()

        # Rate limiting
        if is_rate_limited(client_ip):
            self._send_json({"error": "Too many attempts, please wait"}, 429)
            return

        # Parse multipart form data
        content_type = self.headers.get('Content-Type', '')
        if 'multipart/form-data' not in content_type:
            self._send_json({"error": "Expected multipart/form-data"}, 400)
            return

        # Extract boundary
        boundary = None
        for part in content_type.split(';'):
            part = part.strip()
            if part.startswith('boundary='):
                boundary = part[len('boundary='):]
                break
        if not boundary:
            self._send_json({"error": "Missing boundary in Content-Type"}, 400)
            return

        content_length = int(self.headers.get('Content-Length', 0))
        if content_length > 50 * 1024 * 1024:  # 50MB limit
            self._send_json({"error": "File too large (max 50MB)"}, 413)
            return
        body = self.rfile.read(content_length)

        # Parse multipart parts manually
        boundary_bytes = boundary.encode('utf-8')
        parts = body.split(b'--' + boundary_bytes)
        fields = {}  # name -> value (str)
        file_content = None
        file_name = ''

        for part in parts:
            if part in (b'', b'--\r\n', b'--'):
                continue
            # Split headers from body
            if b'\r\n\r\n' not in part:
                continue
            header_section, part_body = part.split(b'\r\n\r\n', 1)
            # Strip trailing \r\n
            if part_body.endswith(b'\r\n'):
                part_body = part_body[:-2]

            headers_str = header_section.decode('utf-8', errors='replace')
            # Extract field name and filename from Content-Disposition
            field_name = None
            part_filename = ''
            for line in headers_str.split('\r\n'):
                if line.lower().startswith('content-disposition:'):
                    for item in line.split(';'):
                        item = item.strip()
                        if item.startswith('name="') and item.endswith('"'):
                            field_name = item[6:-1]
                        if item.startswith('filename="') and item.endswith('"'):
                            part_filename = item[10:-1]

            if field_name == 'file' and part_filename:
                file_content = part_body
                file_name = part_filename
            elif field_name:
                fields[field_name] = part_body.decode('utf-8', errors='replace')

        # Validate required fields
        name = fields.get('name', '').strip()
        password = fields.get('password', '')

        if not name:
            self._send_json({"error": "Display name is required"}, 400)
            return
        if file_content is None:
            self._send_json({"error": "No file uploaded"}, 400)
            return

        # Authenticate with tracker password
        event_tracker_pwds = event.get('tracker_password', []) if event else []
        if event_tracker_pwds:
            if password not in event_tracker_pwds:
                record_failed_auth(client_ip)
                log(f"[EVENT {eid}] Upload auth failed from {client_ip}")
                self._send_json({"error": "Invalid event password"}, 401)
                return

        # Parse track file based on extension
        ext = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
        try:
            if ext == 'gpx':
                entries = parse_gpx_to_entries(file_content.decode('utf-8'), name)
            elif ext == 'fit':
                entries = parse_fit_to_entries(file_content, name)
            else:
                self._send_json({"error": f"Unsupported file type: .{ext} (use .gpx or .fit)"}, 400)
                return
        except Exception as e:
            log(f"[EVENT {eid}] {ext.upper()} parse error: {e}")
            self._send_json({"error": f"Failed to parse {ext.upper()} file: {e}"}, 400)
            return

        if not entries:
            self._send_json({"error": f"No trackpoints found in {ext.upper()} file"}, 400)
            return

        # Get event tracker
        tracker = get_event_tracker(eid)
        if not tracker:
            self._send_json({"error": "Could not get event tracker"}, 500)
            return

        if not tracker.daily_logger:
            self._send_json({"error": "Track logging not enabled"}, 500)
            return

        # Group entries by local date in the event timezone
        event_tz = ZoneInfo(event.get('timezone', 'Australia/Sydney') if event else 'Australia/Sydney')
        date_groups = defaultdict(list)
        for entry in entries:
            local_dt = datetime.fromtimestamp(entry['ts'], tz=event_tz)
            date_str = local_dt.strftime('%Y_%m_%d')
            date_groups[date_str].append(entry)

        # Merge each day's entries via DailyLogger (holds _write_lock to
        # prevent data loss from concurrent appends during read-modify-write)
        merged_files = []
        errors = []
        for date_str, day_entries in date_groups.items():
            try:
                tracker.daily_logger.merge_entries(date_str, day_entries)
                merged_files.append(f"{date_str}.jsonl")
            except Exception as e:
                log(f"[EVENT {eid}] Merge failed for {date_str}: {e}")
                errors.append(f"{date_str}.jsonl: {e}")

        # Regenerate summaries and .gz files for modified log files.
        # Back-date stale summaries so generate_log_summaries() doesn't skip
        # them due to mtime-based caching (not deleted: that would lose admin
        # edits such as sublogs and hidden flags).
        if merged_files:
            for fname in merged_files:
                date_str = fname.replace('.jsonl', '')
                for suffix in ('_summary.json',):
                    stale = tracker.log_dir / f"{date_str}{suffix}"
                    if stale.exists():
                        os.utime(stale, (0, 0))
            try:
                generate_log_summaries(tracker.log_dir)
            except Exception as e:
                log(f"[EVENT {eid}] Summary regeneration failed: {e}")
            try:
                self._compress_log_files(tracker.log_dir, merged_files)
            except Exception as e:
                log(f"[EVENT {eid}] Log compression failed: {e}")

        if errors:
            log(f"[EVENT {eid}] Upload partial failure: {errors}")
            self._send_json({
                "error": f"Some files failed: {'; '.join(errors)}",
                "success": len(merged_files) > 0,
                "points": len(entries),
                "files": merged_files
            }, 207)  # Multi-Status
        else:
            log(f"[EVENT {eid}] Uploaded {len(entries)} {ext.upper()} points for '{name}' to {merged_files}")
            self._send_json({
                "success": True,
                "points": len(entries),
                "files": sorted(merged_files)
            })

    def _handle_event_post(self, path: str):
        """Handle POST requests for per-event endpoints."""
        eid, subpath = self._parse_event_path(path)
        if eid is None:
            self._send_json({"error": "Invalid event path"}, 400)
            return

        # Check if event exists
        if _event_manager:
            event = _event_manager.get_event(eid)
            if not event:
                self._send_json({"error": f"Event {eid} not found"}, 404)
                return
        # sign-on: admins can still sign people off after the event is archived
        # (public sign-on checks the archived flag itself)
        if subpath.startswith('/signon/') and _event_manager and event:
            self._handle_signon('POST', eid, event, subpath)
            return
        if _event_manager and event.get('archived'):
            self._send_json({"error": f"Event {eid} is archived"}, 400)
            return

        # Upload track endpoint - uses tracker password, not admin password
        if subpath == '/upload-track':
            self._handle_track_upload(eid, event)
            return

        # Registration endpoints - public, no auth required
        if subpath == '/register':
            self._handle_registration(eid)
            return
        if subpath == '/register/confirm':
            self._handle_registration_confirm(eid)
            return

        # Admin endpoints require per-event admin auth
        if subpath == '/admin/settings' and self._auth_blocked():
            self._send_json({"error": "Too many tries, wait a few seconds"}, 429)
            return
        if not self._check_event_admin_auth(eid):
            self._send_json({"error": "Unauthorized"}, 401)
            return

        if subpath == '/admin/clear-tracks':
            tracker = get_event_tracker(eid)
            if tracker:
                tracker.clear_tracks()
                self._send_json({"success": True, "message": f"Event {eid} tracks cleared"})
            else:
                self._send_json({"error": "Could not get event tracker"}, 500)

        elif subpath == '/admin/course':
            # Save course for this event
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                course = json.loads(body)
                course['updated'] = time.time()
                course['updated_iso'] = datetime.now().isoformat()

                tracker = get_event_tracker(eid)
                if tracker:
                    with course_lock(eid):
                        # Rotate existing course before saving new one
                        if tracker.course_file.exists():
                            rotate_file(tracker.course_file)
                        save_json_atomic(tracker.course_file, course)
                    log(f"[EVENT {eid}] Course saved: {len(course.get('marks', []))} marks")
                    self._send_json({"success": True})
                else:
                    self._send_json({"error": "Could not get event tracker"}, 500)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath.startswith('/admin/courses/'):
            # Save a named course
            from urllib.parse import unquote
            course_name = unquote(subpath[len('/admin/courses/'):])
            if not course_name:
                self._send_json({"error": "Course name required"}, 400)
                return
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                course = json.loads(body)
                course['saved'] = time.time()

                # ?create=1: only if no course has this name (409 otherwise);
                # ?replace=1: the course it replaces goes to the recycle bin
                q = parse_qs(urlparse(self.path).query)
                create = q.get('create', [''])[0] == '1'
                replace = q.get('replace', [''])[0] == '1'
                tracker = get_event_tracker(eid)
                if tracker:
                    with course_lock(eid):
                        courses = load_json_file(tracker.courses_file, {})
                        if create and course_name in courses:
                            self._send_json({"error": f"Course '{course_name}' already exists", "exists": True}, 409)
                            return
                        if replace and course_name in courses:
                            bin_course(tracker, course_name, courses[course_name])
                        courses[course_name] = course
                        save_json_atomic(tracker.courses_file, courses)
                    log(f"[EVENT {eid}] Named course saved: '{course_name}'")
                    self._send_json({"success": True})
                else:
                    self._send_json({"error": "Could not get event tracker"}, 500)
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath == '/admin/courses-rename':
            # Rename a named course: {"from": old, "to": new}; 404 if old is gone,
            # 409 if new exists. Atomic, so nothing goes in the recycle bin.
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                req = json.loads(self.rfile.read(content_length).decode('utf-8'))
                old, new = req.get('from'), req.get('to')
                if not isinstance(old, str) or not isinstance(new, str) or not old or not new:
                    self._send_json({"error": "from and to names required"}, 400)
                    return
                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return
                with course_lock(eid):
                    courses = load_json_file(tracker.courses_file, {})
                    if old not in courses:
                        self._send_json({"error": f"Course '{old}' not found"}, 404)
                        return
                    if new in courses:
                        self._send_json({"error": f"Course '{new}' already exists", "exists": True}, 409)
                        return
                    courses[new] = courses.pop(old)
                    save_json_atomic(tracker.courses_file, courses)
                log(f"[EVENT {eid}] Named course renamed: '{old}' -> '{new}'")
                self._send_json({"success": True})
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath == '/admin/settings':
            # Event Settings (home.html): {"set": {key: value}, "reset": [key]}
            data = self._read_json_object(64 * 1024)
            if data is None:
                return
            try:
                view = _event_manager.update_admin_settings(eid, data.get('set', {}), data.get('reset', []))
            except ValueError as e:
                self._send_json({"error": str(e)}, 400)
                return
            except RuntimeError as e:
                self._send_json({"error": str(e)}, 500)
                return
            self._send_json(view if view else {"error": "Event not found"}, 200 if view else 404,
                            extra_headers=SETTINGS_HEADERS)

        elif subpath == '/admin/home':
            # Set the event's home map location (event admin): one of the Event Settings
            data = self._read_json_object(4096)
            if data is None:
                return
            lat, lon = data.get('lat'), data.get('lon')
            if lat is None or lon is None:
                self._send_json({"error": "lat/lon required"}, 400)
                return
            try:
                view = _event_manager.update_admin_settings(eid, {'home': {'lat': lat, 'lon': lon}}, [])
            except ValueError as e:
                self._send_json({"error": str(e)}, 400)
                return
            except RuntimeError as e:
                self._send_json({"error": str(e)}, 500)
                return
            if view:
                h = view['settings']['home']
                self._send_json({"success": True, "home_lat": h['lat'], "home_lon": h['lon']})
            else:
                self._send_json({"error": f"Event {eid} not found"}, 404)

        elif subpath == '/admin/info':
            # Save custom event info
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                info_data = {
                    'info': str(data.get('info', '')),
                    'updated': time.time(),
                    'updated_iso': datetime.now().isoformat()
                }

                info_file = tracker.data_dir / 'info.json'
                tmp_file = info_file.with_suffix('.tmp')
                with open(tmp_file, 'w') as f:
                    json.dump(info_data, f, indent=2)
                tmp_file.rename(info_file)

                log(f"[EVENT {eid}] Event info saved")
                self._send_json({"success": True})

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath.startswith('/admin/user/'):
            # Create or update a user override for this event
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/user/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return

            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                override = {}
                if 'name' in data:
                    override['name'] = str(data['name'])
                if 'role' in data and data['role'] in ('sailor', 'support', 'spectator', 'buoy'):
                    override['role'] = data['role']
                if 'hidden' in data:
                    override['hidden'] = bool(data['hidden'])
                if 'info' in data:
                    override['info'] = str(data['info'])
                # empty string clears the division (key omitted from the stored entry)
                if 'division' in data and str(data['division']).strip():
                    override['division'] = str(data['division']).strip()

                if override:
                    # Prefer did:XXX key if device has a did
                    store_key = user_id
                    pos = tracker.position_tracker.current_positions.get(user_id)
                    if pos and pos.get("did"):
                        store_key = f"did:{pos['did']}"
                        override["_last_id"] = user_id
                        # Remove old sailor_id entry if migrating to did key
                        if user_id in tracker.user_overrides and store_key != user_id:
                            del tracker.user_overrides[user_id]
                    else:
                        # Device not in live positions (e.g. tracks cleared):
                        # reuse an existing did: entry that last belonged to
                        # this id, else a plain-id save would leave a stale
                        # did: duplicate that wins when the device returns
                        for key, ov in tracker.user_overrides.items():
                            if key.startswith("did:") and ov.get("_last_id") == user_id:
                                store_key = key
                                override["_last_id"] = user_id
                                break
                    tracker.user_overrides[store_key] = override
                    save_user_overrides(tracker.users_file, tracker.user_overrides)
                    # Refresh positions file
                    write_current_positions(
                        tracker.position_tracker.current_positions,
                        tracker.positions_file,
                        tracker.user_overrides,
                        tracker.position_tracker.position_tails
                    )
                    log(f"[EVENT {eid}] User override set for {user_id} (key={store_key}): {override}")
                    self._send_json({"success": True, "user_id": user_id, "override": override})
                else:
                    self._send_json({"error": "No valid fields (name, role, info, division)"}, 400)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath.startswith('/admin/registration/'):
            # Update registration fields (email is the key, cannot be changed)
            from urllib.parse import unquote
            email_key = unquote(subpath[len('/admin/registration/'):]).lower()
            if not email_key:
                self._send_json({"error": "Email required"}, 400)
                return

            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)
            except (json.JSONDecodeError, ValueError):
                self._send_json({"error": "Invalid JSON"}, 400)
                return

            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": "Could not get event tracker"}, 500)
                return

            reg_file = registrations_file(tracker)
            if not reg_file.exists():
                self._send_json({"error": "Registration not found"}, 404)
                return

            editable_fields = ('name', 'phone', 'sail_number', 'wcaa', 'club', 'gender', 'weight', 'dob', 'days')
            entries = []
            found = False
            with open(reg_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get('email', '').lower() == email_key and not found:
                        for field in editable_fields:
                            if field in data:
                                entry[field] = data[field]
                        found = True
                    entries.append(entry)

            if not found:
                self._send_json({"error": "Registration not found"}, 404)
                return

            tmp_file = reg_file.with_suffix('.tmp')
            with open(tmp_file, 'w') as f:
                for entry in entries:
                    f.write(json.dumps(entry) + '\n')
            tmp_file.rename(reg_file)
            log(f"[EVENT {eid}] Registration updated by admin for {email_key}")
            self._send_json({"success": True, "message": "Registration updated"})

        elif subpath == '/admin/state':
            # Set the event-scope tracking state. Body: {"state": "tracking"|"idle"}
            if not _event_manager:
                self._send_json({"error": "Multi-event mode required"}, 400)
                return
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body_raw = self.rfile.read(content_length).decode('utf-8')
                body = json.loads(body_raw) if body_raw else {}
            except (json.JSONDecodeError, ValueError):
                self._send_json({"error": "Invalid JSON"}, 400)
                return
            new_state = body.get("state")
            if new_state not in ("tracking", "idle"):
                self._send_json({"error": "state must be 'tracking' or 'idle'"}, 400)
                return
            if not _event_manager.set_event_state(eid, new_state):
                self._send_json({"error": f"Event {eid} not found"}, 404)
                return
            self._send_json({"success": True, "event_id": eid, "state": new_state})

        elif subpath == '/admin/stop-all':
            # Send remote stop command to all active trackers
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": f"Event {eid} not found"}, 404)
                return

            # Set event-scope state so trackers joining *after* this call also
            # default to race-day idle. Pass idle_submode="race" explicitly —
            # set_event_state() leaves submode untouched when omitted, which
            # would let a stale "overnight" from an earlier /admin/sleep-all
            # leak into future reconnects.
            if _event_manager:
                _event_manager.set_event_state(eid, "idle", idle_submode="race")

            stopped_ids = []
            for user_id, pos in tracker.position_tracker.current_positions.items():
                if not pos.get("stopped", False):
                    queue_pending_command(f"{eid}:{user_id}", "stop")
                    send_proactive_command(f"{eid}:{user_id}", "stop")
                    for listener in _protocol_listeners:
                        listener.set_idle(eid, user_id, True)
                    set_user_sleep_flag(eid, user_id, False)
                    stopped_ids.append(user_id)

            log(f"[EVENT {eid}] Remote stop-all queued for {len(stopped_ids)} trackers: {stopped_ids}")
            self._send_json({"success": True, "stopped_count": len(stopped_ids), "user_ids": stopped_ids})

        elif subpath == '/admin/sleep-all':
            # Put every CURRENT idle tracker into overnight (MODE5) deep sleep
            # until the next morning wake (per-unit sleep_until). Trackers that
            # join LATER are governed by the night-sleep SCHEDULE, not this
            # one-shot, so the event state stays plain "idle" (race), not a
            # sticky overnight submode.
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": f"Event {eid} not found"}, 404)
                return
            if _event_manager:
                _event_manager.set_event_state(eid, "idle", idle_submode="race")
            sleep_ids = []
            for user_id in list(tracker.position_tracker.current_positions.keys()):
                for listener in _protocol_listeners:
                    if hasattr(listener, "set_idle"):
                        try:
                            listener.set_idle(eid, user_id, True, submode="overnight",
                                              overnight_until=event_next_window_end(eid))
                        except TypeError:
                            # JT808Listener doesn't yet take submode — fall back
                            listener.set_idle(eid, user_id, True)
                set_user_sleep_flag(eid, user_id, True)
                sleep_ids.append(user_id)
            log(f"[EVENT {eid}] Remote sleep-all (MODE5 overnight) queued for {len(sleep_ids)} trackers: {sleep_ids}")
            self._send_json({"success": True, "sleep_count": len(sleep_ids), "user_ids": sleep_ids})

        elif subpath.startswith('/admin/sleep/'):
            # Per-tracker overnight (MODE5) idle.
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/sleep/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return
            for listener in _protocol_listeners:
                if hasattr(listener, "set_idle"):
                    try:
                        listener.set_idle(eid, user_id, True, submode="overnight",
                                          overnight_until=event_next_window_end(eid))
                    except TypeError:
                        listener.set_idle(eid, user_id, True)
            # Mark sleep in current_positions even if no listener has a
            # live connection — V667 idle TCP often dies between wake
            # cycles. This makes the UI show SLEEP immediately and lets
            # the next reconnect's login handler pick MODE5.
            set_user_sleep_flag(eid, user_id, True)
            log(f"[EVENT {eid}] Remote sleep (MODE5 overnight) queued for {user_id}")
            self._send_json({"success": True, "user_id": user_id, "event_id": eid})

        elif subpath.startswith('/admin/stop/'):
            # Send remote stop command to a user
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/stop/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return

            queue_pending_command(f"{eid}:{user_id}", "stop")
            send_proactive_command(f"{eid}:{user_id}", "stop")
            for listener in _protocol_listeners:
                listener.set_idle(eid, user_id, True)
            set_user_sleep_flag(eid, user_id, False)
            log(f"[EVENT {eid}] Remote stop queued for {user_id}")
            self._send_json({"success": True, "user_id": user_id, "event_id": eid})

        elif subpath.startswith('/admin/cancel-assist/'):
            # Send remote cancel assist command to a user
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/cancel-assist/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return

            queue_pending_command(f"{eid}:{user_id}", "cancel_assist")
            send_proactive_command(f"{eid}:{user_id}", "cancel_assist")
            for listener in _protocol_listeners:
                listener.cancel_assist(eid, user_id)
            log(f"[EVENT {eid}] Remote cancel assist queued for {user_id}")
            self._send_json({"success": True, "user_id": user_id, "event_id": eid})

        elif subpath == '/admin/start-all':
            # Send remote start command to all idle trackers
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": f"Event {eid} not found"}, 404)
                return

            # Set event-scope state so trackers joining *after* this call also
            # default to active tracking.
            if _event_manager:
                _event_manager.set_event_state(eid, "tracking")

            started_ids = []
            for user_id, pos in tracker.position_tracker.current_positions.items():
                if pos.get("idle", False):
                    queue_pending_command(f"{eid}:{user_id}", "start")
                    send_proactive_command(f"{eid}:{user_id}", "start")
                    for listener in _protocol_listeners:
                        listener.set_idle(eid, user_id, False)
                    set_user_sleep_flag(eid, user_id, False)
                    started_ids.append(user_id)

            log(f"[EVENT {eid}] Remote start-all queued for {len(started_ids)} idle trackers: {started_ids}")
            self._send_json({"success": True, "started_count": len(started_ids), "user_ids": started_ids})

        elif subpath == '/admin/shutdown-all':
            # Send remote shutdown command to all idle trackers
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": f"Event {eid} not found"}, 404)
                return

            shutdown_ids = []
            for user_id, pos in tracker.position_tracker.current_positions.items():
                if pos.get("idle", False):
                    queue_pending_command(f"{eid}:{user_id}", "shutdown")
                    send_proactive_command(f"{eid}:{user_id}", "shutdown")
                    shutdown_ids.append(user_id)

            log(f"[EVENT {eid}] Remote shutdown-all queued for {len(shutdown_ids)} idle trackers: {shutdown_ids}")
            self._send_json({"success": True, "shutdown_count": len(shutdown_ids), "user_ids": shutdown_ids})

        elif subpath.startswith('/admin/start/'):
            # Send remote start command to a single idle user
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/start/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return

            queue_pending_command(f"{eid}:{user_id}", "start")
            send_proactive_command(f"{eid}:{user_id}", "start")
            for listener in _protocol_listeners:
                listener.set_idle(eid, user_id, False)
            set_user_sleep_flag(eid, user_id, False)
            log(f"[EVENT {eid}] Remote start queued for {user_id}")
            self._send_json({"success": True, "user_id": user_id, "event_id": eid})

        elif subpath.startswith('/admin/shutdown/'):
            # Send remote shutdown command to a single user
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/shutdown/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return

            queue_pending_command(f"{eid}:{user_id}", "shutdown")
            send_proactive_command(f"{eid}:{user_id}", "shutdown")
            log(f"[EVENT {eid}] Remote shutdown queued for {user_id}")
            self._send_json({"success": True, "user_id": user_id, "event_id": eid})

        elif re.match(r'^/log/[^/]+/hidden$', subpath):
            # Hide/unhide a log or one of its sublogs from non-admin viewers:
            # {"hidden": bool, "sublog": index (optional), "start_ts": sublog start (optional check)}
            log_file = subpath[len('/log/'):-len('/hidden')]
            data = self._read_json_object()
            if data is None:
                return
            hidden = data.get('hidden')
            sub = data.get('sublog')
            if not isinstance(hidden, bool):
                self._send_json({"error": "hidden must be true or false"}, 400)
                return
            if sub is not None and (not isinstance(sub, int) or isinstance(sub, bool)):
                self._send_json({"error": "sublog must be an index"}, 400)
                return

            def edit(entry):
                target = entry
                if sub is not None:
                    target, err = self._sublog_at(entry, sub, data.get('start_ts'), data)
                    if err:
                        return err
                elif data.get('start_ts') is not None and entry.get('start_ts') != data.get('start_ts'):
                    # the file now holds a different log (rotated since the page loaded)
                    return ("Log has changed, reload and try again", 409)
                if hidden:
                    target['hidden'] = True
                else:
                    target.pop('hidden', None)
                what = f"sublog '{target.get('name', '')}' of {log_file}" if sub is not None else log_file
                log(f"[EVENT {eid}] {'Hid' if hidden else 'Unhid'} {what}")
                return None
            self._edit_log_summary(eid, log_file, edit)

        elif re.match(r'^/log/[^/]+/sublog/\d+/name$', subpath):
            # Rename a sublog: {"new_name": str, "start_ts", "end_ts", "name": current name}
            # (the current identity is checked, so a stale page can't rename another race)
            m = re.match(r'^/log/([^/]+)/sublog/(\d+)/name$', subpath)
            log_file, sub = m.group(1), int(m.group(2))
            data = self._read_json_object()
            if data is None:
                return
            new_name = self._sublog_name(data.get('new_name'))
            if new_name is None:
                self._send_json({"error": f"name must be 1 to {self.SUBLOG_NAME_MAX} characters, without control characters"}, 400)
                return
            if 'start_ts' not in data or 'name' not in data:
                self._send_json({"error": "start_ts and name required"}, 400)
                return

            def edit(entry):
                sublog, err = self._sublog_at(entry, sub, data.get('start_ts'), data)
                if err:
                    return err
                if self._sublog_taken(entry, new_name, sublog.get('start_ts'), sublog.get('end_ts'), skip=sub):
                    return ("Another race with the same times already has that name", 409)
                old = sublog.get('name', '')
                sublog['name'] = new_name
                log(f"[EVENT {eid}] Renamed sublog {old!r} of {log_file} to {new_name!r}")
                return None
            self._edit_log_summary(eid, log_file, edit)

        elif re.match(r'^/log/[^/]+/sublog/\d+/course$', subpath):
            # Course as laid for one sublog: {"course": {...} or null to reset to
            # the planned course, "start_ts": sublog start (optional check)}
            m = re.match(r'^/log/([^/]+)/sublog/(\d+)/course$', subpath)
            log_file, sub = m.group(1), int(m.group(2))
            data = self._read_json_object()
            if data is None:
                return
            if 'course' not in data:
                self._send_json({"error": "course required (null to reset)"}, 400)
                return
            course = data['course']
            if course is not None:
                err = validate_course(course)
                if err:
                    self._send_json({"error": err}, 400)
                    return

            def edit(entry):
                sublog, err = self._sublog_at(entry, sub, data.get('start_ts'), data)
                if err:
                    return err
                if course is None:
                    sublog.pop('course', None)
                    sublog.pop('course_saved', None)
                else:
                    sublog['course'] = course
                    sublog['course_saved'] = time.time()
                log(f"[EVENT {eid}] {'Reset' if course is None else 'Set'} course for sublog "
                    f"'{sublog.get('name', '')}' of {log_file}")
                return None
            self._edit_log_summary(eid, log_file, edit)

        elif subpath.startswith('/log/') and '/sublog' in subpath:
            # Add a sublog (race marker) to a log file's summary
            # URL format: /log/{log_file}/sublog
            parts = subpath[5:].split('/sublog')
            if len(parts) != 2 or parts[1] != '':
                self._send_json({"error": "Invalid sublog path"}, 400)
                return
            log_file = parts[0]
            if not log_file:
                self._send_json({"error": "Log file required"}, 400)
                return

            data = self._read_json_object()
            if data is None:
                return
            if 'name' not in data or 'start_ts' not in data or 'end_ts' not in data:
                self._send_json({"error": "name, start_ts, and end_ts required"}, 400)
                return
            try:
                start_ts = int(data['start_ts'])
                end_ts = int(data['end_ts'])
            except (TypeError, ValueError, OverflowError):
                self._send_json({"error": "start_ts and end_ts must be numbers"}, 400)
                return
            name = self._sublog_name(data['name'])
            if name is None:
                self._send_json({"error": f"name must be 1 to {self.SUBLOG_NAME_MAX} characters, without control characters"}, 400)
                return
            if start_ts >= end_ts:
                self._send_json({"error": "start_ts must be before end_ts"}, 400)
                return

            def edit(entry):
                if self._sublog_taken(entry, name, start_ts, end_ts):
                    return ("A race with the same times already has that name", 409)
                entry.setdefault('sublogs', []).append({
                    'name': name,
                    'start_ts': start_ts,
                    'end_ts': end_ts
                })
                entry['sublogs'].sort(key=lambda x: x.get('start_ts', 0))
                log(f"[EVENT {eid}] Added sublog {name!r} to {log_file}")
                return None
            self._edit_log_summary(eid, log_file, edit)

        elif subpath == '/admin/races':
            # Create a new race
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)
                name = str(data.get('name', '')).strip()
                if not name:
                    self._send_json({"error": "Race name required"}, 400)
                    return

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                next_id, races = load_races(tracker.data_dir)
                race = {"id": next_id, "name": name, "start_ts": None, "end_ts": None, "finishers": []}
                races.append(race)
                save_races(tracker.data_dir, next_id + 1, races)
                log(f"[EVENT {eid}] Race created: {name} (id={next_id})")
                self._send_json(race)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif re.match(r'^/admin/races/\d+/start$', subpath):
            # Set race start time
            race_id = int(subpath.split('/')[3])
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)
                start_ts = data.get('start_ts')
                if start_ts is not None:
                    start_ts = float(start_ts)

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                next_id, races = load_races(tracker.data_dir)
                race = next((r for r in races if r['id'] == race_id), None)
                if not race:
                    self._send_json({"error": f"Race {race_id} not found"}, 404)
                    return

                race['start_ts'] = start_ts
                # Clearing start time also clears all results
                if start_ts is None:
                    if race['finishers']:
                        log(f"[EVENT {eid}] Race {race_id} reset — clearing {len(race['finishers'])} results: {json.dumps(race['finishers'])}")
                    race['finishers'] = []
                    race['end_ts'] = None
                save_races(tracker.data_dir, next_id, races)
                log(f"[EVENT {eid}] Race {race_id} start set to {start_ts}")
                self._send_json(race)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif re.match(r'^/admin/races/\d+/end$', subpath):
            # Set race end time
            race_id = int(subpath.split('/')[3])
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)
                end_ts = data.get('end_ts')
                if end_ts is not None:
                    end_ts = float(end_ts)

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                next_id, races = load_races(tracker.data_dir)
                race = next((r for r in races if r['id'] == race_id), None)
                if not race:
                    self._send_json({"error": f"Race {race_id} not found"}, 404)
                    return

                race['end_ts'] = end_ts
                save_races(tracker.data_dir, next_id, races)
                log(f"[EVENT {eid}] Race {race_id} end set to {end_ts}")
                self._send_json(race)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif re.match(r'^/admin/races/\d+/finish$', subpath):
            # Record a finish
            race_id = int(subpath.split('/')[3])
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)
                sailor_id = str(data.get('sailor_id', '')).strip()
                finish_ts = float(data.get('finish_ts', 0))
                if not sailor_id:
                    self._send_json({"error": "sailor_id required"}, 400)
                    return

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                next_id, races = load_races(tracker.data_dir)
                race = next((r for r in races if r['id'] == race_id), None)
                if not race:
                    self._send_json({"error": f"Race {race_id} not found"}, 404)
                    return

                # Check for duplicate
                if any(f['sailor_id'] == sailor_id for f in race['finishers']):
                    self._send_json({"error": f"Sailor {sailor_id} already has a result in this race"}, 400)
                    return

                # Look up display name from user overrides
                finisher = {
                    "sailor_id": sailor_id,
                    "finish_ts": finish_ts,
                    "status": "finished"
                }
                if tracker.user_overrides:
                    pos = tracker.position_tracker.current_positions.get(sailor_id, {})
                    override = get_user_override(tracker.user_overrides, sailor_id, pos.get("did"))
                    if override and override.get('name'):
                        finisher["displayid"] = override['name']
                name = data.get('name')     # the page's name for a sailor without one (sign-on list, added by hand)
                if 'displayid' not in finisher and isinstance(name, str) and name.strip():
                    finisher["displayid"] = name.strip()[:160]   # a sign-on name (100) and sail (20)
                race['finishers'].append(finisher)
                save_races(tracker.data_dir, next_id, races)
                log(f"[EVENT {eid}] Race {race_id}: {sailor_id} finished at {finish_ts}")
                self._send_json(race)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif re.match(r'^/admin/races/\d+/dnf$', subpath):
            # Mark sailor as DNF
            race_id = int(subpath.split('/')[3])
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)
                sailor_id = str(data.get('sailor_id', '')).strip()
                if not sailor_id:
                    self._send_json({"error": "sailor_id required"}, 400)
                    return

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                next_id, races = load_races(tracker.data_dir)
                race = next((r for r in races if r['id'] == race_id), None)
                if not race:
                    self._send_json({"error": f"Race {race_id} not found"}, 404)
                    return

                # Check for duplicate
                if any(f['sailor_id'] == sailor_id for f in race['finishers']):
                    self._send_json({"error": f"Sailor {sailor_id} already has a result in this race"}, 400)
                    return

                # Look up display name from user overrides
                finisher = {
                    "sailor_id": sailor_id,
                    "finish_ts": None,
                    "status": "dnf"
                }
                if tracker.user_overrides:
                    pos = tracker.position_tracker.current_positions.get(sailor_id, {})
                    override = get_user_override(tracker.user_overrides, sailor_id, pos.get("did"))
                    if override and override.get('name'):
                        finisher["displayid"] = override['name']
                name = data.get('name')     # the page's name for a sailor without one (sign-on list, added by hand)
                if 'displayid' not in finisher and isinstance(name, str) and name.strip():
                    finisher["displayid"] = name.strip()[:160]   # a sign-on name (100) and sail (20)
                race['finishers'].append(finisher)
                save_races(tracker.data_dir, next_id, races)
                log(f"[EVENT {eid}] Race {race_id}: {sailor_id} DNF")
                self._send_json(race)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif re.match(r'^/admin/races/\d+/dns$', subpath):
            # Mark sailor as DNS (Did Not Start)
            race_id = int(subpath.split('/')[3])
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(body)
                sailor_id = str(data.get('sailor_id', '')).strip()
                if not sailor_id:
                    self._send_json({"error": "sailor_id required"}, 400)
                    return

                tracker = get_event_tracker(eid)
                if not tracker:
                    self._send_json({"error": "Could not get event tracker"}, 500)
                    return

                next_id, races = load_races(tracker.data_dir)
                race = next((r for r in races if r['id'] == race_id), None)
                if not race:
                    self._send_json({"error": f"Race {race_id} not found"}, 404)
                    return

                # Check for duplicate
                if any(f['sailor_id'] == sailor_id for f in race['finishers']):
                    self._send_json({"error": f"Sailor {sailor_id} already has a result in this race"}, 400)
                    return

                # Look up display name from user overrides
                finisher = {
                    "sailor_id": sailor_id,
                    "finish_ts": None,
                    "status": "dns"
                }
                if tracker.user_overrides:
                    pos = tracker.position_tracker.current_positions.get(sailor_id, {})
                    override = get_user_override(tracker.user_overrides, sailor_id, pos.get("did"))
                    if override and override.get('name'):
                        finisher["displayid"] = override['name']
                name = data.get('name')     # the page's name for a sailor without one (sign-on list, added by hand)
                if 'displayid' not in finisher and isinstance(name, str) and name.strip():
                    finisher["displayid"] = name.strip()[:160]   # a sign-on name (100) and sail (20)
                race['finishers'].append(finisher)
                save_races(tracker.data_dir, next_id, races)
                log(f"[EVENT {eid}] Race {race_id}: {sailor_id} DNS")
                self._send_json(race)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath == '/admin/simulator/start':
            # Start a simulation for this event
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8') if content_length > 0 else '{}'
                data = json.loads(body) if body else {}

                with _simulations_lock:
                    if eid in _active_simulations and _active_simulations[eid]['thread'].is_alive():
                        self._send_json({"error": "Simulation already running for this event"}, 409)
                        return

                tracker = get_event_tracker(eid)
                if not tracker or not tracker.course_file.exists():
                    self._send_json({"error": "Course must be set before starting simulator"}, 400)
                    return

                course_path = str(tracker.course_file)
                tp = event.get('tracker_password', [])
                tracker_pwd = tp[0] if tp else ""

                device_type = data.get('device_type', 'phone')
                if device_type not in ('phone', 'gt06'):
                    self._send_json({"error": f"Unknown device_type {device_type!r}; "
                                              f"must be 'phone' or 'gt06'"}, 400)
                    return
                config = {
                    'device_type': device_type,
                    'num_sailors': int(data.get('num_sailors', 5)),
                    'num_support': int(data.get('num_support', 1)),
                    'wind_direction': float(data['wind_direction']) if data.get('wind_direction') is not None else None,
                    'speed': float(data.get('speed', 12)),
                    'laps': int(data.get('laps', 3)),
                    'max_duration': int(data.get('max_duration', 3600)),
                    'speedup': max(1.0, min(50.0, float(data.get('speedup', 1)))),
                    'start_at_start': data.get('start_type', 'from_start') == 'from_start',
                }

                stop_ev = threading.Event()
                speedup_ref = [config['speedup']]
                t = threading.Thread(
                    target=_run_simulator_thread,
                    args=(eid, config, stop_ev, course_path, tracker_pwd, _server_port,
                          speedup_ref),
                    daemon=True
                )
                with _simulations_lock:
                    _active_simulations[eid] = {
                        'thread': t,
                        'stop_event': stop_ev,
                        'config': config,
                        'start_time': time.time(),
                        'status': {'updates_sent': 0, 'sailors_finished': 0, 'elapsed_s': 0},
                        'speedup_ref': speedup_ref,
                    }
                t.start()
                self._send_json({"success": True})

            except (json.JSONDecodeError, ValueError) as e:
                self._send_json({"error": f"Invalid request: {e}"}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath == '/admin/simulator/stop':
            # Stop a running simulation
            with _simulations_lock:
                sim = _active_simulations.get(eid)
                if sim:
                    sim['stop_event'].set()
                    del _active_simulations[eid]
            self._send_json({"success": True})

        elif subpath == '/admin/simulator/speedup':
            # Update speedup of a running simulation
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8') if content_length > 0 else '{}'
                data = json.loads(body) if body else {}
                new_speedup = max(1.0, min(50.0, float(data.get('speedup', 1))))

                with _simulations_lock:
                    sim = _active_simulations.get(eid)
                    if sim and sim['thread'].is_alive():
                        sim['speedup_ref'][0] = new_speedup
                        sim['config']['speedup'] = new_speedup
                        self._send_json({"success": True, "speedup": new_speedup})
                    else:
                        self._send_json({"error": "No simulation running"}, 404)
            except (json.JSONDecodeError, ValueError) as e:
                self._send_json({"error": f"Invalid request: {e}"}, 400)

        else:
            self._send_json({"error": "Not found"}, 404)

    def _handle_registration(self, eid: int):
        """Handle POST /api/event/{eid}/register — public registration."""
        import random

        try:
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._send_json({"error": "Invalid JSON"}, 400)
            return

        name = str(data.get('name', '')).strip()
        email_addr = str(data.get('email', '')).strip().lower()
        if not name or not email_addr:
            self._send_json({"error": "Name and email are required"}, 400)
            return

        tracker = get_event_tracker(eid)
        if not tracker:
            self._send_json({"error": "Could not get event tracker"}, 500)
            return

        # Get event name for email from address
        event = _event_manager.get_event(eid) if _event_manager else None
        event_name = event.get('name', '') if event else ''

        # Build confirmation URL from Referer or Origin header
        from urllib.parse import urlencode, quote
        referer = self.headers.get('Referer', '')
        if referer:
            # Strip any existing query/fragment from the referer
            page_url = referer.split('?')[0].split('#')[0]
        else:
            origin = self.headers.get('Origin', '')
            page_url = origin  # fallback; may be empty

        reg_file = registrations_file(tracker)

        # Build new entry from submitted data
        new_entry = {
            'name': name,
            'email': email_addr,
            'phone': str(data.get('phone', '')).strip(),
            'sail_number': str(data.get('sail_number', '')).strip(),
            'wcaa': str(data.get('wcaa', '')).strip(),
            'club': str(data.get('club', '')).strip(),
            'gender': str(data.get('gender', '')).strip(),
            'weight': data.get('weight'),
            'dob': str(data.get('dob', '')).strip(),
            'days': str(data.get('days', 'Both')).strip(),
        }

        # Validate DOB if provided
        dob = new_entry['dob']
        if dob:
            m = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{4})$', dob)
            if not m:
                self._send_json({"error": "Date of birth must be DD/MM/YYYY"}, 400)
                return
            day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if month < 1 or month > 12 or day < 1 or day > 31 or year < 1920 or year > 2026:
                self._send_json({"error": "Date of birth out of range"}, 400)
                return
            import calendar
            if day > calendar.monthrange(year, month)[1]:
                self._send_json({"error": "Invalid day for that month"}, 400)
                return

        new_entry['registered'] = time.time()
        new_entry['registered_iso'] = datetime.now().isoformat()

        # Check if email already exists
        entries = []
        existing_idx = -1
        if reg_file.exists():
            with open(reg_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get('email', '').lower() == email_addr:
                        existing_idx = len(entries)
                    entries.append(entry)

        if existing_idx >= 0:
            existing = entries[existing_idx]
            if existing.get('confirmed'):
                # Already confirmed — update fields, keep confirmed
                new_entry['confirmed'] = True
                entries[existing_idx] = new_entry
                tmp_file = reg_file.with_suffix('.tmp')
                with open(tmp_file, 'w') as f:
                    for entry in entries:
                        f.write(json.dumps(entry) + '\n')
                tmp_file.rename(reg_file)
                log(f"[EVENT {eid}] Registration updated for {email_addr} (already confirmed)")
                self._send_json({"success": True, "already_confirmed": True, "message": "Registration updated"})
                return
            else:
                # Unconfirmed — regenerate code, update fields
                code = f"{random.randint(0, 999999):06d}"
                new_entry['confirmed'] = False
                new_entry['code'] = code
                entries[existing_idx] = new_entry
                tmp_file = reg_file.with_suffix('.tmp')
                with open(tmp_file, 'w') as f:
                    for entry in entries:
                        f.write(json.dumps(entry) + '\n')
                tmp_file.rename(reg_file)
                confirm_url = f"{page_url}?confirm={quote(email_addr)}&code={code}" if page_url else ""
                send_confirmation_email(email_addr, code, event_name, confirm_url)
                log(f"[EVENT {eid}] Registration re-submitted for {email_addr}")
                self._send_json({"success": True, "message": "Confirmation code sent to your email"})
                return

        # New registration
        code = f"{random.randint(0, 999999):06d}"
        new_entry['confirmed'] = False
        new_entry['code'] = code
        with open(reg_file, 'a') as f:
            f.write(json.dumps(new_entry) + '\n')
        confirm_url = f"{page_url}?confirm={quote(email_addr)}&code={code}" if page_url else ""
        send_confirmation_email(email_addr, code, event_name, confirm_url)
        admin_emails = event.get('admin_emails', '') if event else ''
        if admin_emails:
            send_admin_registration_notify(admin_emails, new_entry, event_name)
        log(f"[EVENT {eid}] New registration for {name} ({email_addr})")
        self._send_json({"success": True, "message": "Confirmation code sent to your email"})

    def _handle_registration_confirm(self, eid: int):
        """Handle POST /api/event/{eid}/register/confirm — confirm registration with code."""
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._send_json({"error": "Invalid JSON"}, 400)
            return

        email_addr = str(data.get('email', '')).strip().lower()
        code = str(data.get('code', '')).strip()
        if not email_addr or not code:
            self._send_json({"error": "Email and code are required"}, 400)
            return

        tracker = get_event_tracker(eid)
        if not tracker:
            self._send_json({"error": "Could not get event tracker"}, 500)
            return

        reg_file = registrations_file(tracker)
        if not reg_file.exists():
            self._send_json({"error": "Registration not found"}, 404)
            return

        entries = []
        found = False
        with open(reg_file, 'r') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get('email', '').lower() == email_addr and not found:
                    if entry.get('confirmed'):
                        self._send_json({"error": "Already confirmed"}, 400)
                        return
                    if entry.get('code') != code:
                        self._send_json({"error": "Invalid confirmation code"}, 400)
                        return
                    entry['confirmed'] = True
                    entry.pop('code', None)
                    entry['confirmed_at'] = time.time()
                    entry['confirmed_at_iso'] = datetime.now().isoformat()
                    found = True
                entries.append(entry)

        if not found:
            self._send_json({"error": "Registration not found"}, 404)
            return

        tmp_file = reg_file.with_suffix('.tmp')
        with open(tmp_file, 'w') as f:
            for entry in entries:
                f.write(json.dumps(entry) + '\n')
        tmp_file.rename(reg_file)
        log(f"[EVENT {eid}] Registration confirmed for {email_addr}")
        self._send_json({"success": True, "message": "Registration confirmed"})

    def _handle_event_delete(self, path: str):
        """Handle DELETE requests for per-event endpoints."""
        eid, subpath = self._parse_event_path(path)
        if eid is None:
            self._send_json({"error": "Invalid event path"}, 400)
            return

        if not self._check_event_admin_auth(eid):
            self._send_json({"error": "Unauthorized"}, 401)
            return

        if subpath == '/admin/course':
            tracker = get_event_tracker(eid)
            if tracker:
                with course_lock(eid):
                    rotated = rotate_file(tracker.course_file)
                if rotated:
                    log(f"[EVENT {eid}] Course deleted (rotated)")
            self._send_json({"success": True})

        elif subpath.startswith('/admin/courses/'):
            from urllib.parse import unquote
            course_name = unquote(subpath[len('/admin/courses/'):])
            if not course_name:
                self._send_json({"error": "Course name required"}, 400)
                return
            tracker = get_event_tracker(eid)
            if tracker and tracker.courses_file.exists():
                try:
                    with course_lock(eid):
                        courses = load_json_file(tracker.courses_file, {})
                        if course_name in courses:
                            bin_course(tracker, course_name, courses[course_name])
                            del courses[course_name]
                            save_json_atomic(tracker.courses_file, courses)
                            log(f"[EVENT {eid}] Named course deleted: '{course_name}'")
                    self._send_json({"success": True})
                except Exception as e:
                    self._send_json({"error": str(e)}, 500)
            else:
                self._send_json({"success": True})

        elif subpath.startswith('/admin/deleted-courses/'):
            # Remove one entry from the recycle bin (e.g. once restored): /admin/deleted-courses/<id>
            entry_id = subpath[len('/admin/deleted-courses/'):]
            if not re.fullmatch(r'[0-9a-f]{32}', entry_id):
                self._send_json({"error": "Bad entry id"}, 400)
                return
            tracker = get_event_tracker(eid)
            try:
                removed = 0
                if tracker:
                    with course_lock(eid):
                        deleted = load_deleted_courses(tracker)
                        kept = [e for e in deleted if e.get('id') != entry_id]
                        removed = len(deleted) - len(kept)
                        if removed:
                            save_deleted_courses(tracker, kept)
                self._send_json({"success": True, "removed": removed})
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif subpath.startswith('/admin/user/'):
            from urllib.parse import unquote
            user_id = unquote(subpath[len('/admin/user/'):])
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return

            tracker = get_event_tracker(eid)
            if tracker:
                removed = False
                # Remove sailor_id entry
                if user_id in tracker.user_overrides:
                    del tracker.user_overrides[user_id]
                    removed = True
                # Remove did:XXX entry if device has a did
                pos = tracker.position_tracker.current_positions.get(user_id)
                if pos and pos.get("did"):
                    did_key = f"did:{pos['did']}"
                    if did_key in tracker.user_overrides:
                        del tracker.user_overrides[did_key]
                        removed = True
                # Also remove did: entries that last belonged to this id, so
                # deleting an offline device doesn't leave a stale override
                for key in [k for k, ov in tracker.user_overrides.items()
                            if k.startswith("did:") and ov.get("_last_id") == user_id]:
                    del tracker.user_overrides[key]
                    removed = True
                if removed:
                    save_user_overrides(tracker.users_file, tracker.user_overrides)
                    write_current_positions(
                        tracker.position_tracker.current_positions,
                        tracker.positions_file,
                        tracker.user_overrides,
                        tracker.position_tracker.position_tails
                    )
                    log(f"[EVENT {eid}] User override removed for {user_id}")
            self._send_json({"success": True, "user_id": user_id})

        elif subpath.startswith('/log/') and '/sublog/' in subpath:
            # Delete a sublog (race marker) from a log file's summary
            # URL format: /log/{log_file}/sublog/{index}
            parts = subpath[5:].split('/sublog/')
            if len(parts) != 2:
                self._send_json({"error": "Invalid sublog path"}, 400)
                return
            log_file = parts[0]
            try:
                sublog_index = int(parts[1])
            except ValueError:
                self._send_json({"error": "Invalid sublog index"}, 400)
                return

            # ?start_ts=&end_ts=&name= (optional): the race the page meant, refused if the
            # index now points at a different one
            q = parse_qs(urlparse(self.path).query)
            ident = {}
            try:
                for k in ('start_ts', 'end_ts'):
                    if k in q:
                        ident[k] = int(q[k][0])
            except ValueError:
                self._send_json({"error": "Invalid sublog identity"}, 400)
                return
            if 'name' in q:
                ident['name'] = q['name'][0]

            def edit(entry):
                _, err = self._sublog_at(entry, sublog_index, ident.get('start_ts'), ident)
                if err:
                    return err
                removed = entry['sublogs'].pop(sublog_index)
                log(f"[EVENT {eid}] Removed sublog '{removed.get('name', 'unnamed')}' from {log_file}")
                return None
            self._edit_log_summary(eid, log_file, edit)

        elif re.match(r'^/admin/races/\d+$', subpath):
            # Delete a race
            race_id = int(subpath.split('/')[3])
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": "Could not get event tracker"}, 500)
                return

            next_id, races = load_races(tracker.data_dir)
            deleted_race = next((r for r in races if r['id'] == race_id), None)
            if not deleted_race:
                self._send_json({"error": f"Race {race_id} not found"}, 404)
                return

            races = [r for r in races if r['id'] != race_id]
            save_races(tracker.data_dir, next_id, races)
            log(f"[EVENT {eid}] Race {race_id} deleted: {json.dumps(deleted_race)}")
            self._send_json({"success": True})

        elif re.match(r'^/admin/races/\d+/finish/.+$', subpath):
            # Undo a finish - DELETE /admin/races/{id}/finish/{sailor_id}
            parts = subpath.split('/')
            race_id = int(parts[3])
            from urllib.parse import unquote
            sailor_id = unquote(parts[5])

            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": "Could not get event tracker"}, 500)
                return

            next_id, races = load_races(tracker.data_dir)
            race = next((r for r in races if r['id'] == race_id), None)
            if not race:
                self._send_json({"error": f"Race {race_id} not found"}, 404)
                return

            removed = [f for f in race['finishers'] if f['sailor_id'] == sailor_id]
            if not removed:
                self._send_json({"error": f"Sailor {sailor_id} not found in race {race_id}"}, 404)
                return

            race['finishers'] = [f for f in race['finishers'] if f['sailor_id'] != sailor_id]
            save_races(tracker.data_dir, next_id, races)
            log(f"[EVENT {eid}] Race {race_id}: undid result for {sailor_id}: {json.dumps(removed[0])}")
            self._send_json(race)

        elif subpath.startswith('/admin/registration/'):
            # Delete a registration by email
            from urllib.parse import unquote
            email = unquote(subpath[len('/admin/registration/'):])
            if not email:
                self._send_json({"error": "Email required"}, 400)
                return
            tracker = get_event_tracker(eid)
            if not tracker:
                self._send_json({"error": "Could not get event tracker"}, 500)
                return
            reg_file = registrations_file(tracker)
            if not reg_file.exists():
                self._send_json({"error": "No registrations found"}, 404)
                return
            entries = []
            removed_entries = []
            with open(reg_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get('email', '').lower() == email.lower():
                        entry['deleted_at'] = time.time()
                        entry['deleted_at_iso'] = datetime.now().isoformat()
                        removed_entries.append(entry)
                        continue
                    entries.append(entry)
            if removed_entries:
                # Append to deleted log
                deleted_file = registrations_file(tracker, 'registrations_deleted.jsonl')
                with open(deleted_file, 'a') as f:
                    for entry in removed_entries:
                        f.write(json.dumps(entry) + '\n')
                # Rewrite active registrations
                tmp_file = reg_file.with_suffix('.tmp')
                with open(tmp_file, 'w') as f:
                    for entry in entries:
                        f.write(json.dumps(entry) + '\n')
                tmp_file.rename(reg_file)
                log(f"[EVENT {eid}] Registration removed for {email}")
                self._send_json({"success": True})
            else:
                self._send_json({"error": f"Registration not found for {email}"}, 404)

        else:
            self._send_json({"error": "Not found"}, 404)

    def do_POST(self):
        """Handle POST requests."""
        path = urlparse(self.path).path

        # Tracker endpoint - UDP fallback via HTTP POST
        if path == '/api/tracker':
            self._handle_tracker_post()
            return

        # Per-event endpoints
        if path.startswith('/api/event/'):
            self._handle_event_post(path)
            return

        # Manager endpoint - create event
        if path == '/api/manage/event':
            if not self._check_manager_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return
            self._handle_create_event()
            return

        # Manager GT06 device-management endpoints
        if path.startswith('/api/manage/gt06/') or path == '/api/manage/server/restart':
            self._handle_gt06_manage_post(path)
            return

        # Manager SimBase SIM-management endpoints
        if path.startswith('/api/manage/simbase/'):
            self._handle_simbase_manage_post(path)
            return

        if path == '/api/admin/stop-all':
            # Send remote stop command to all active trackers
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            event_id = int(query_params.get('event_id', [1])[0])

            stopped_ids = []

            tracker = get_event_tracker(event_id)
            if tracker:
                positions = tracker.position_tracker.current_positions
            else:
                positions = {}

            for user_id, pos in positions.items():
                if not pos.get("stopped", False):
                    queue_pending_command(f"{event_id}:{user_id}", "stop")
                    send_proactive_command(f"{event_id}:{user_id}", "stop")
                    stopped_ids.append(user_id)

            log(f"[ADMIN] Remote stop-all queued for {len(stopped_ids)} trackers (event {event_id}): {stopped_ids}")
            self._send_json({"success": True, "stopped_count": len(stopped_ids), "user_ids": stopped_ids})

        elif path.startswith('/api/admin/stop/'):
            # Send remote stop command to a user
            user_id = path[len('/api/admin/stop/'):]
            if not user_id:
                self._send_json({"error": "User ID required"}, 400)
                return

            # Get event ID from query parameter or use default
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            event_id = int(query_params.get('event_id', [1])[0])

            queue_pending_command(f"{event_id}:{user_id}", "stop")
            send_proactive_command(f"{event_id}:{user_id}", "stop")
            log(f"[ADMIN] Remote stop queued for {user_id} (event {event_id})")
            self._send_json({"success": True, "user_id": user_id, "event_id": event_id})

        else:
            self._send_json({"error": "Not found"}, 404)

    def _handle_tracker_post(self):
        """Handle tracker position updates via HTTP POST (UDP fallback).

        Accepts the same JSON format as UDP packets, returns ACK response.
        Supports multi-event mode via 'eid' field (defaults to 1).
        Uses per-event tracker password for authentication if configured.
        """
        client_ip = self._get_client_ip()
        recv_time = time.time()

        try:
            content_length = int(self.headers.get('Content-Length', 0))
            # Tracker JSON packets are tiny; cap at 64 KB so a hostile or
            # broken client can't make us slurp arbitrary bytes into memory.
            MAX_TRACKER_BODY = 64 * 1024
            if content_length > MAX_TRACKER_BODY:
                log(f"[HTTP] /api/tracker oversized body ({content_length} bytes) from {client_ip}")
                self._send_json({"error": "Payload too large"}, 413)
                return
            body = self.rfile.read(content_length).decode('utf-8')
            packet = json.loads(body)

            # Sanitize packet inputs
            packet = sanitize_tracker_packet(packet)

            # Extract fields with defaults (same as UDP handler)
            sailor_id = packet.get("id", "???")
            seq = packet.get("sq", 0)
            ts = packet.get("ts", 0)
            speed = packet.get("spd", 0.0)
            heading = packet.get("hdg", 0)
            assist = packet.get("ast", False)
            battery = packet.get("bat", -1)
            charging = packet.get("chg")  # Charging status (optional boolean)
            signal = packet.get("sig", -1)
            heart_rate = packet.get("hr")  # Heart rate in bpm (optional, from Wear OS)
            role = packet.get("role", "sailor")
            version = packet.get("ver", "?")
            flags = packet.get("flg", {})
            battery_drain_rate = packet.get("bdr")
            os_version = packet.get("os")  # OS version string (optional)
            horizontal_accuracy = packet.get("hac")  # Horizontal accuracy in meters (optional)
            nsats = packet.get("nsats")  # Number of GPS satellites (optional)
            stopped = packet.get("stopped", False)  # User deliberately stopped tracking
            idle = packet.get("idle", False)  # Idle heartbeat (no GPS)
            device_id = packet.get("did")  # Stable device identifier (optional)

            # Extract event ID (default to 1 for backwards compatibility)
            eid = packet.get("eid", 1)

            # Multi-event mode: look up event and check per-event password
            event = _event_manager.get_event(eid)
            if not event:
                log(f"[POST] Event {eid} not found for {sailor_id}")
                self._send_json({"ack": seq, "ts": int(recv_time), "error": "event", "msg": f"Event {eid} not found"}, 404)
                return
            if event.get('archived'):
                log(f"[POST] Event {eid} is archived, rejecting {sailor_id}")
                self._send_json({"ack": seq, "ts": int(recv_time), "error": "event", "msg": f"Event {eid} is archived"}, 400)
                return

            # Check per-event tracker password
            event_tracker_pwds = event.get('tracker_password', [])
            if event_tracker_pwds:
                if is_rate_limited(client_ip, sailor_id):
                    log(f"[AUTH] Rate limited for {sailor_id} from {client_ip} os={os_version} ver={version}")
                    self._send_json({"ack": seq, "ts": int(recv_time), "error": "auth", "msg": "Too many attempts"}, 429)
                    return
                packet_pwd = packet.get("pwd", "")
                if packet_pwd not in event_tracker_pwds:
                    record_failed_auth(client_ip, sailor_id)
                    # Log only the length, never the value — a misconfigured
                    # client could send a real event password to the wrong
                    # event and we don't want that in logs.
                    log(f"[AUTH] Failed for event {eid} user={sailor_id} pwd_len={len(packet_pwd)} os={os_version} ver={version} from {client_ip}")
                    self._send_json({"ack": seq, "ts": int(recv_time), "error": "auth", "msg": "Invalid password"}, 401)
                    return

            # Check for auth-only request (no position update)
            if packet.get("auth_check"):
                log(f"[AUTH] Checkuser OK for event {eid} user={sailor_id} from {client_ip} os={os_version} ver={version}")
                self._send_json({"ack": seq, "ts": int(recv_time)})
                return

            # Get or create the event tracker
            tracker = get_event_tracker(eid)
            if not tracker:
                log(f"[POST] ERROR: Could not get tracker for event {eid}")
                self._send_json({"error": "Could not initialize event tracker"}, 500)
                return
            event_name = event.get('name', f'Event {eid}')
            assist_enabled = event.get('assist_enabled', True)

            # Check for 1Hz array format vs single position
            pos_array = packet.get("pos")
            if pos_array and isinstance(pos_array, list) and len(pos_array) > 0:
                last_pos = pos_array[-1]
                lat = last_pos[1] if len(last_pos) > 1 else 0.0
                lon = last_pos[2] if len(last_pos) > 2 else 0.0
                ts = last_pos[0] if len(last_pos) > 0 else ts
            else:
                lat = packet.get("lat", 0.0)
                lon = packet.get("lon", 0.0)

            # Clear assist flag if assist is disabled for this event
            if not assist_enabled:
                assist = False

            # Process through event tracker
            tracker.process_position(
                sailor_id=sailor_id,
                lat=lat,
                lon=lon,
                speed=speed,
                heading=heading,
                ts=ts,
                assist=assist,
                battery=battery,
                signal=signal,
                role=role,
                version=version,
                flags=flags,
                src_ip=client_ip,
                source="POST",
                battery_drain_rate=battery_drain_rate,
                heart_rate=heart_rate,
                os_version=os_version,
                horizontal_accuracy=horizontal_accuracy,
                nsats=nsats,
                pos_array=pos_array,
                stopped=stopped,
                idle=idle,
                charging=charging,
                sq=seq,
                did=device_id
            )

            # Send ACK response (same format as UDP)
            ack_response = {"ack": seq, "ts": int(recv_time), "event": event_name}
            if not assist_enabled:
                ack_response["assist"] = False

            # Include effective role (admin override or self-reported)
            override = get_user_override(tracker.user_overrides, sailor_id, device_id)
            ack_response["eRole"] = override.get("role", role) if override else role

            # Always include idle_interval so idle clients receive idle=0 when disabled
            idle_interval = event.get('idle_interval', 0)
            ack_response["idle"] = idle_interval

            # Check if any sailor has active assist (for support boat alerts)
            any_assist = any(
                pos.get('ast', False)
                for sid, pos in tracker.position_tracker.current_positions.items()
                if _effective_role(tracker.user_overrides, sid, pos) == 'sailor'
            )
            if any_assist:
                ack_response["any_assist"] = True

            # Check for pending command
            cmd_key = f"{eid}:{sailor_id}"
            if cmd_key in _pending_commands:
                cmd, queued_time, expiry = _pending_commands[cmd_key]
                if recv_time - queued_time < expiry:
                    ack_response["cmd"] = cmd
                    log(f"[POST] Sending {cmd} command to {sailor_id} (event {eid})")
                del _pending_commands[cmd_key]

            self._send_json(ack_response)

        except json.JSONDecodeError as e:
            log(f"[POST] JSON PARSE ERROR from {client_ip}: {e}")
            self._send_json({"error": "Invalid JSON"}, 400)
        except Exception as e:
            log(f"[POST] ERROR from {client_ip}: {e}")
            self._send_json({"error": str(e)}, 500)

    # Top-level gt06.json keys editable from the settings tab, with coercion.
    _GT06_INT_KEYS = {
        "default_eid", "idle_hbt_interval", "idle_poll_interval",
        "idle_loc_interval", "idle_keepalive_interval", "overnight_interval_min",
        "idle_gps_rst_time", "idle_gps_off_resend_sec", "cxzt_poll_min",
        "reconnect_grace_sec", "idle_stuck_bounce", "idle_stuck_loc_per_min",
        "idle_stuck_max_bounces", "idle_stuck_window_sec",
        "idle_acc_on_interval", "idle_acc_off_interval",
        "slow_speed_seconds", "slow_loc_interval", "lag_remediation_sec",
        "lag_drain_interval", "lag_restore_sec", "lag_remediation_cooldown_sec",
        "lag_remediation_max_retries", "lag_drain_max_sec",
    }
    _GT06_NUM_KEYS = {"slow_speed_knots"}

    def _handle_gt06_config_post(self):
        """POST /api/manage/gt06/config — edit gt06.json (default event,
        overnight, idle/slow/lag settings, night-sleep schedule, or the whole
        file via raw_config), persist, and hot-apply with no restart. Already
        manager-authed + listener-checked by the caller."""
        try:
            n = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
        except (ValueError, json.JSONDecodeError):
            self._send_json({"error": "Invalid JSON"}, 400)
            return
        path = _gt06_listener.gt06_config_path
        if not path:
            self._send_json({"error": "No gt06 config path configured"}, 400)
            return

        # Advanced: replace the entire gt06.json with a validated dict.
        if isinstance(body.get("raw_config"), dict):
            disk = body["raw_config"]
            if not isinstance(disk.get("devices", {}), dict):
                self._send_json({"error": "devices must be an object"}, 400)
                return
            if "default_eid" in disk:
                try:
                    disk["default_eid"] = int(disk["default_eid"])
                except (ValueError, TypeError):
                    self._send_json({"error": "default_eid must be an integer"}, 400)
                    return
            if "sleep_schedule" in disk:
                try:
                    disk["sleep_schedule"] = {**(disk.get("sleep_schedule") or {}),
                                              **clean_sleep_schedule(disk["sleep_schedule"])}
                except ValueError as e:
                    self._send_json({"error": str(e)}, 400)
                    return
            if "night_idle" in disk:
                try:
                    disk["night_idle"] = {**(disk.get("night_idle") or {}),
                                          **clean_night_idle(disk["night_idle"])}
                except ValueError as e:
                    self._send_json({"error": str(e)}, 400)
                    return
        else:
            # Structured partial merge into the current on-disk config.
            try:
                disk = json.load(open(path)) if Path(path).exists() else {}
            except Exception:
                disk = {}
            for k in self._GT06_INT_KEYS:
                if k in body:
                    try:
                        disk[k] = int(body[k])
                    except (ValueError, TypeError):
                        self._send_json({"error": f"{k} must be an integer"}, 400)
                        return
            for k in self._GT06_NUM_KEYS:
                if k in body:
                    try:
                        disk[k] = float(body[k])
                    except (ValueError, TypeError):
                        self._send_json({"error": f"{k} must be a number"}, 400)
                        return
            if 'overnight_mode_number' in body:
                if body['overnight_mode_number'] not in (1, 4, 5):
                    self._send_json({"error": "overnight_mode_number must be 1, 4 or 5"}, 400)
                    return
                disk['overnight_mode_number'] = body['overnight_mode_number']
            if 'firmware_overrides' in body and isinstance(body['firmware_overrides'], dict):
                disk['firmware_overrides'] = body['firmware_overrides']
            if 'login_strict' in body:
                disk['login_strict'] = bool(body['login_strict'])
            if 'sleep_schedule' in body and isinstance(body['sleep_schedule'], dict):
                try:
                    clean = clean_sleep_schedule(body['sleep_schedule'])
                except ValueError as e:
                    self._send_json({"error": str(e)}, 400)
                    return
                disk['sleep_schedule'] = {**(disk.get('sleep_schedule') or {}), **clean}
            if 'night_idle' in body and isinstance(body['night_idle'], dict):
                try:
                    clean = clean_night_idle(body['night_idle'])
                except ValueError as e:
                    self._send_json({"error": str(e)}, 400)
                    return
                disk['night_idle'] = {**(disk.get('night_idle') or {}), **clean}
        try:
            _atomic_write_json(path, disk)
        except Exception as e:
            self._send_json({"error": f"Could not write config: {e}"}, 500)
            return
        # Hot-apply: re-load through the same path the listener used at startup.
        _gt06_listener.reload_config(load_gt06_config(Path(path), log_func=log))
        log("[MANAGE] GT06 config updated via web UI (hot-applied)")
        self._send_json({"success": True, "config": _gt06_listener.gt06_config})

    def _handle_gt06_users_post(self):
        """POST /api/manage/gt06/users — edit the global GT06 default name/hide store
        (html/gt06_users.json), a fallback for per-event users.json. Body:
        {"users": {sailor_id: {"name": str, "hidden": bool}}}. Persists atomically,
        hot-reloads, and refreshes every event's current_positions.json so the new
        names/hides apply live. Manager-authed by the caller."""
        global _gt06_user_defaults
        try:
            n = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
        except (ValueError, json.JSONDecodeError):
            self._send_json({"error": "Invalid JSON"}, 400)
            return
        users_in = body.get('users')
        if not isinstance(users_in, dict):
            self._send_json({"error": "users must be an object"}, 400)
            return
        # MERGE into the existing store (don't replace): only the posted sids are
        # touched, so saving a search-filtered subset never drops other trackers'
        # defaults. An empty entry (no name, not hidden) clears that sid.
        store = {k: dict(v) for k, v in _gt06_user_defaults.items()}
        for sid, v in users_in.items():
            if not isinstance(v, dict):
                continue
            name = str(v.get('name') or '').strip()
            hidden = bool(v.get('hidden'))
            if not name and not hidden:
                store.pop(str(sid), None)
                continue
            entry = {}
            if name:
                entry['name'] = name
            if hidden:
                entry['hidden'] = True
            store[str(sid)] = entry
        p = _gt06_users_path()
        if not p:
            self._send_json({"error": "No static dir configured"}, 400)
            return
        try:
            _atomic_write_json(p, {"updated": time.time(),
                                   "updated_iso": datetime.now().isoformat(),
                                   "users": store})
        except Exception as e:
            self._send_json({"error": f"Could not write gt06_users.json: {e}"}, 500)
            return
        _gt06_user_defaults = store
        # Refresh every event's positions so the new names/hides take effect live.
        # Snapshot each event's positions UNDER its lock (positions are mutated by
        # the listener threads), then write outside the lock — avoids racing the
        # live dict (RuntimeError: dict changed size during iteration).
        for eid, tr in list(_event_trackers.items()):
            try:
                pt = tr.position_tracker
                with pt._lock:
                    snap = {sid: dict(pos) for sid, pos in pt.current_positions.items()}
                    tails = dict(pt.position_tails)
                write_current_positions(snap, tr.positions_file, tr.user_overrides, tails)
            except Exception as e:
                log(f"[MANAGE] gt06_users refresh failed for event {eid}: {e}")
        log(f"[MANAGE] gt06_users.json updated ({len(store)} entries), "
            f"refreshed {len(_event_trackers)} events")
        self._send_json({"success": True, "count": len(store)})

    def _handle_gt06_manage_post(self, path):
        """Manager-level GT06 device management + server restart.

        Routes (all require manager auth):
          POST /api/manage/gt06/tracker/{imei}            set per-device config
          POST /api/manage/gt06/tracker/{imei}/refresh    queue cxzt# probe
          POST /api/manage/gt06/tracker/{imei}/reboot     queue RESET#
          POST /api/manage/gt06/tracker/{imei}/disconnect close the TCP socket
          POST /api/manage/gt06/tracker/{imei}/command    queue arbitrary command
          POST /api/manage/gt06/tracker/{imei}/firmware-update  OTA to gt06.json fota_url
          POST /api/manage/server/restart                 restart the server
        """
        if not self._check_manager_auth():
            self._send_json({"error": "Unauthorized"}, 401)
            return

        if path == '/api/manage/server/restart':
            log("[MANAGE] Server restart requested via web UI")
            self._send_json({"success": True, "restarting": True})
            # Flush the response, then re-exec this process. os.execv keeps the
            # same PID (clean under systemd) and reloads all code + config.
            try:
                self.wfile.flush()
            except Exception:
                pass
            _schedule_server_restart()
            return

        if _gt06_listener is None:
            self._send_json({"error": "GT06 listener not running"}, 404)
            return

        if path == '/api/manage/gt06/config':
            self._handle_gt06_config_post()
            return

        if path == '/api/manage/gt06/users':
            self._handle_gt06_users_post()
            return

        from urllib.parse import unquote
        # Two path segments so /params/fetch and /params/set route (the params GET
        # lives on the GET side).
        m = re.match(r'^/api/manage/gt06/tracker/([^/]+)((?:/[a-z-]+){0,2})?$', path)
        if not m:
            self._send_json({"error": "Not found"}, 404)
            return
        imei = unquote(m.group(1))
        action = (m.group(2) or '').lstrip('/')

        if action == 'params/fetch':
            ok, payload = _gt06_listener.params_fetch(imei)
            payload = dict(payload or {})
            payload["success"] = ok
            payload["imei"] = imei
            # 409: another operator's fetch is in flight; its replies would be
            # consumed by whoever polls first.
            code = 200 if ok else (409 if 'already running' in str(payload.get('error')) else 404)
            self._send_json(payload, code)
            return
        if action == 'params/set':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8') if content_length else '{}'
                req = json.loads(body)
            except (json.JSONDecodeError, ValueError):
                self._send_json({"error": "Invalid JSON"}, 400)
                return
            # A JSON list or a non-string key would raise inside the handler and
            # abort the request instead of returning a clean 400.
            if not isinstance(req, dict):
                self._send_json({"error": "body must be a JSON object"}, 400)
                return
            key = req.get('key')
            if not isinstance(key, str) or not key.strip():
                self._send_json({"error": "key required"}, 400)
                return
            key = key.strip()
            ok, err = _gt06_listener.params_set(imei, key, req.get('value'),
                                                req.get('value2'))
            self._send_json({"success": ok, "imei": imei, "key": key, "error": err},
                            200 if ok else (404 if err == 'device not connected' else 400))
            return

        if action == 'refresh':
            ok = _gt06_listener.refresh_device(imei)
            self._send_json({"success": ok, "imei": imei,
                             "error": None if ok else "device not connected"},
                            200 if ok else 404)
            return
        if action == 'reboot':
            ok = _gt06_listener.reboot_device(imei)
            self._send_json({"success": ok, "imei": imei,
                             "error": None if ok else "device not connected"},
                            200 if ok else 404)
            return
        if action == 'disconnect':
            ok = _gt06_listener.disconnect_device(imei)
            self._send_json({"success": ok, "imei": imei,
                             "error": None if ok else "device not connected"},
                            200 if ok else 404)
            return
        if action == 'command':
            # Queue an arbitrary device command (e.g. SZCS#APN=simbase) over
            # the live TCP link — for devices whose SMS path doesn't work.
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8') if content_length else '{}'
                cmd = (json.loads(body).get('cmd') or '').strip()
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
                return
            if not cmd:
                self._send_json({"error": "cmd required"}, 400)
                return
            # Route by IMEI (authenticated) OR raw login_id (pending recovery).
            ok = _gt06_listener.queue_command_any(imei, cmd)
            self._send_json({"success": ok, "imei": imei, "cmd": cmd,
                             "error": None if ok else "device not connected"},
                            200 if ok else 404)
            return
        if action == 'onboard':
            # Provision a connected unit: compute+push its TERIID over the live link
            # (single-connection guarded), then persist eid + provisioned=true so it
            # authenticates when it reconnects with the TERIID. {imei} = the unit's
            # imei (authenticated) or raw login_id (pending).
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8') if content_length else '{}'
                eid = int(json.loads(body).get('eid'))
            except (ValueError, TypeError, json.JSONDecodeError):
                self._send_json({"error": "valid eid required"}, 400)
                return
            res = _gt06_listener.onboard_unit(imei, eid)
            if not res.get("ok"):
                self._send_json({"success": False, "error": res.get("error")}, 400)
                return
            real = res["imei"]
            ok, err = _gt06_listener.set_device_config(real, {"eid": eid, "provisioned": True})
            if not ok:
                self._send_json({"success": False, "imei": real,
                                 "error": f"TERIID pushed but persist failed: {err}"}, 500)
                return
            log(f"[MANAGE] Onboarded GT06 {real} -> event {eid} (TERIID pushed + RESET#)")
            self._send_json({"success": True, "imei": real, "eid": eid})
            return
        if action == 'clean':
            # Forget all record of a device (device_state + pending + gt06.json
            # entry + map row) — for stale/ghost rows. {imei} = imei or login_id.
            ok = _gt06_listener.forget_device(imei)
            self._send_json({"success": ok, "imei": imei,
                             "error": None if ok else "no record found"},
                            200 if ok else 404)
            return
        if action == 'firmware-update':
            # Push the current firmware (gt06.json `fota_url`, normally a symlink to the latest
            # build) to one connected device. The URL lives server-side so the UI cannot pin a
            # stale build, and publishing a new one is a symlink swap.
            ok, detail = _gt06_listener.firmware_update_device(imei)
            self._send_json({"success": ok, "imei": imei,
                             "url": detail if ok else None,
                             "error": None if ok else detail},
                            200 if ok else 404)
            return
        if action == '':
            # Set per-device config (eid / overnight_mode_number / name).
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8') if content_length else '{}'
                updates = json.loads(body)
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
                return
            ok, err = _gt06_listener.set_device_config(imei, updates)
            self._send_json({"success": ok, "imei": imei, "error": err},
                            200 if ok else 400)
            return
        self._send_json({"error": "Not found"}, 404)

    def _handle_simbase_manage_post(self, path):
        """Manager-level SimBase SIM management.

        Routes (all require manager auth):
          POST /api/manage/simbase/sim/{iccid}/state   body {"state": "enabled"|"disabled"}
          POST /api/manage/simbase/state               body {"state": ..., "iccids": [...]}
        """
        if not self._check_manager_auth():
            self._send_json({"error": "Unauthorized"}, 401)
            return
        if not _simbase_api_key:
            self._send_json({"error": "SimBase API key not configured"}, 404)
            return
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length).decode('utf-8') if content_length else '{}'
            data = json.loads(body)
        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON"}, 400)
            return
        state = data.get('state')
        if state not in ('enabled', 'disabled'):
            self._send_json({"error": "state must be 'enabled' or 'disabled'"}, 400)
            return

        m = re.match(r'^/api/manage/simbase/sim/([0-9A-Za-z]+)/state$', path)
        if m:
            iccid = m.group(1)
            try:
                simbase_set_state(iccid, state)
            except Exception as e:
                log(f"[SIMBASE] set state failed for {iccid}: {e}")
                self._send_json({"success": False, "iccid": iccid, "error": str(e)}, 502)
                return
            simbase_invalidate_cache()
            log(f"[SIMBASE] {iccid} -> {state}")
            self._send_json({"success": True, "iccid": iccid, "state": state})
            return

        if path == '/api/manage/simbase/state':
            iccids = data.get('iccids')
            if not isinstance(iccids, list) or not iccids:
                self._send_json({"error": "iccids must be a non-empty list"}, 400)
                return
            errors = {}

            def set_one(iccid):
                try:
                    simbase_set_state(str(iccid), state)
                except Exception as e:
                    errors[str(iccid)] = str(e)

            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=SIMBASE_WORKERS) as pool:
                list(pool.map(set_one, iccids))
            simbase_invalidate_cache()
            log(f"[SIMBASE] bulk {state}: {len(iccids) - len(errors)}/{len(iccids)} ok")
            self._send_json({"success": not errors, "state": state,
                             "ok": len(iccids) - len(errors), "errors": errors})
            return

        self._send_json({"error": "Not found"}, 404)

    def _handle_create_event(self):
        """Handle event creation (manager endpoint)."""
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length).decode('utf-8')
            data = json.loads(body)

            if not _event_manager:
                self._send_json({"error": "Multi-event mode not enabled"}, 400)
                return

            name = data.get('name', '').strip()
            if not name:
                self._send_json({"error": "Event name is required"}, 400)
                return

            description = data.get('description', '')
            admin_password = data.get('admin_password', '')
            if not admin_password:
                self._send_json({"error": "Admin password is required"}, 400)
                return

            slug = data.get('slug') or ''
            if isinstance(slug, str):
                slug = slug.strip().lower()

            tracker_password = data.get('tracker_password', '')
            timezone = data.get('timezone', 'Australia/Sydney')
            home_location = data.get('home_location', '')
            home_lat = data.get('home_lat')
            home_lon = data.get('home_lon')

            eid = _event_manager.create_event(
                name=name,
                description=description,
                admin_password=admin_password,
                tracker_password=tracker_password,
                timezone=timezone,
                home_location=home_location,
                home_lat=home_lat,
                home_lon=home_lon,
                slug=slug,
                extra=self._create_extra(data)
            )
            self._send_json({"success": True, "eid": eid})

        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON"}, 400)
        except ValueError as e:
            self._send_json({"error": str(e)}, 400)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    @staticmethod
    def _create_extra(data: dict) -> dict:
        """The update_event fields of a create request"""
        extra = {}
        if 'mark_color' in data:        # checked as for an update (null is refused)
            extra['mark_color'] = data['mark_color']
        if data.get('admin_emails'):
            extra['admin_emails'] = data['admin_emails']
        if data.get('assist_enabled') is not None:
            extra['assist_enabled'] = data['assist_enabled']
        if data.get('idle_interval') is not None:
            extra['idle_interval'] = data['idle_interval']
        if data.get('priority') is not None:
            extra['priority'] = data['priority']
        if data.get('enable_simulator') is not None:
            extra['enable_simulator'] = data['enable_simulator']
        if data.get('enable_sleep') is not None:
            extra['enable_sleep'] = data['enable_sleep']
        if data.get('enable_signon') is not None:
            extra['enable_signon'] = data['enable_signon']
        if data.get('finish_recorder') is not None:
            extra['finish_recorder'] = data['finish_recorder']
        if 'mark_laying' in data:       # checked as for an update (null is refused)
            extra['mark_laying'] = data['mark_laying']
        if 'finish_list' in data:
            extra['finish_list'] = data['finish_list']
        if 'align_magnetic' in data:
            extra['align_magnetic'] = data['align_magnetic']
        if 'sleep_schedule' in data:
            extra['sleep_schedule'] = data['sleep_schedule']
        return extra

    def do_PATCH(self):
        """Handle PATCH requests (for updating events)."""
        path = urlparse(self.path).path

        # Manager endpoint - update event
        match = re.match(r'^/api/manage/event/(\d+)$', path)
        if match:
            if not self._check_manager_auth():
                self._send_json({"error": "Unauthorized"}, 401)
                return

            eid = int(match.group(1))
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length).decode('utf-8')
                updates = json.loads(body)
                if not isinstance(updates, dict):
                    self._send_json({"error": "Expected a JSON object"}, 400)
                    return

                if _event_manager.update_event(eid, updates):
                    self._send_json({"success": True, "eid": eid})
                else:
                    self._send_json({"error": f"Event {eid} not found"}, 404)

            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON"}, 400)
            except ValueError as e:
                self._send_json({"error": str(e)}, 400)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        self._send_json({"error": "Not found"}, 404)

    def do_DELETE(self):
        """Handle DELETE requests."""
        path = urlparse(self.path).path

        # Per-event DELETE endpoints
        if path.startswith('/api/event/'):
            self._handle_event_delete(path)
            return

        self._send_json({"error": "Not found"}, 404)


def run_http_server(port: int):
    """Run HTTP server in a thread."""
    server = ThreadingHTTPServer(('0.0.0.0', port), AdminHTTPHandler)
    log(f"Admin HTTP server listening on port {port}")
    server.serve_forever()


def run_summary_generator(log_dir: Path, interval: int = 60):
    """Background thread to periodically generate log summaries."""
    log(f"[SUMMARY] Background generator started (interval: {interval}s)")
    while True:
        try:
            updated = generate_log_summaries(log_dir)
            if updated > 0:
                log(f"[SUMMARY] Updated {updated} summary file(s)")
        except Exception as e:
            log(f"[SUMMARY] Error in background generator: {e}")
        time.sleep(interval)


def run_log_compressor(log_dir: Path, interval: int = 10, live_window_minutes: int = 20):
    """Background thread to compress log files for efficient serving.

    Creates two compressed files every `interval` seconds if source changed:
    1. YYYY_MM_DD_live.jsonl.gz - Rolling window of last `live_window_minutes` (for live tracking)
    2. YYYY_MM_DD.jsonl.gz - Full compressed log (for historical review)

    Uses atomic writes (temp file + rename) for concurrent read safety.
    """
    import gzip

    if LOG_COMPRESS:
        log(f"[COMPRESS] Background compressor started (interval: {interval}s, live window: {live_window_minutes}min)")
    last_mtime: dict[str, float] = {}

    while True:
        try:
            today = date.today()
            log_file = log_dir / f"{today.strftime('%Y_%m_%d')}.jsonl"
            live_gz_file = log_dir / f"{today.strftime('%Y_%m_%d')}_live.jsonl.gz"
            full_gz_file = log_dir / f"{today.strftime('%Y_%m_%d')}.jsonl.gz"

            if log_file.exists():
                current_mtime = log_file.stat().st_mtime
                cached_mtime = last_mtime.get(log_file.name, 0)

                if current_mtime > cached_mtime:
                    cutoff_ts = int(time.time()) - (live_window_minutes * 60)
                    live_lines = 0
                    total_lines = 0

                    # Generate rolling live file (last N minutes only)
                    tmp_live = live_gz_file.parent / f"{live_gz_file.name}.tmp"
                    with open(log_file, 'r') as f_in:
                        with gzip.open(tmp_live, 'wt') as f_out:
                            for line in f_in:
                                total_lines += 1
                                try:
                                    entry = json.loads(line)
                                    # Check timestamp - use 'ts' field or 'recv_ts'
                                    entry_ts = entry.get('ts', 0)
                                    if entry_ts >= cutoff_ts:
                                        f_out.write(line)
                                        live_lines += 1
                                except json.JSONDecodeError:
                                    pass
                    tmp_live.rename(live_gz_file)

                    # Generate full compressed file (for review page)
                    tmp_full = full_gz_file.parent / f"{full_gz_file.name}.tmp"
                    with open(log_file, 'rb') as f_in:
                        with gzip.open(tmp_full, 'wb') as f_out:
                            f_out.write(f_in.read())
                    tmp_full.rename(full_gz_file)

                    last_mtime[log_file.name] = current_mtime

                    # Log stats
                    orig_size = log_file.stat().st_size
                    live_size = live_gz_file.stat().st_size
                    full_size = full_gz_file.stat().st_size
                    if LOG_COMPRESS:
                        log(f"[COMPRESS] Updated: live={live_size:,}B ({live_lines}/{total_lines} entries), "
                              f"full={full_size:,}B (from {orig_size:,}B)")

        except Exception as e:
            tb_lines = traceback.format_exc().strip().split('\n')[-3:]
            log(f"[COMPRESS] Error: {e}")
            for tb_line in tb_lines:
                log(f"[COMPRESS]   {tb_line}")
        time.sleep(interval)



def _parse_hhmm(s):
    """'HH:MM' -> minutes since midnight, or None."""
    try:
        h, m = str(s).split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h * 60 + m
    except Exception:
        pass
    return None


def _clamp_sleep_interval(now_sec, end, configured):
    """Clamp a scheduled sleep interval (minutes) to the time left in the
    window so a unit never sleeps past its wake time. now_sec is seconds since
    midnight; end is minutes since midnight (the window may wrap midnight).
    Remaining is computed in seconds and floored to whole minutes (conservative
    — so 06:14:59 with an 06:20 end leaves 5 min, not 6). Returns the clamped
    interval, or None when <= 5 min remain (don't sleep — keep the unit idle
    and reachable for the short remainder)."""
    end_sec = end * 60
    remaining = (end_sec - now_sec) if now_sec < end_sec else (86400 - now_sec + end_sec)
    interval = min(configured, remaining // 60)
    return None if interval <= 5 else interval


def clean_sleep_schedule(s):
    """Validate + coerce a sleep_schedule dict (only the keys present). Returns a
    cleaned dict; raises ValueError on any invalid value. Used for the config
    POST and per-event overrides so bad values can't reach the scheduler."""
    if not isinstance(s, dict):
        raise ValueError("sleep_schedule must be an object")
    out = {}
    if "enabled" in s:
        if not isinstance(s["enabled"], bool):
            raise ValueError("sleep_schedule.enabled must be true or false")
        out["enabled"] = s["enabled"]
    for k in ("start", "end"):
        if k in s:
            if _parse_hhmm(s[k]) is None:
                raise ValueError(f"sleep_schedule.{k} must be HH:MM")
            out[k] = s[k]
    if "night_idle" in s:                     # per-event override of gt06.json night_idle.enabled
        if not isinstance(s["night_idle"], bool):
            raise ValueError("sleep_schedule.night_idle must be true or false")
        out["night_idle"] = s["night_idle"]
    if "overnight_mode_number" in s:
        if s["overnight_mode_number"] not in (1, 4, 5):
            raise ValueError("sleep_schedule.overnight_mode_number must be 1, 4 or 5")
        out["overnight_mode_number"] = s["overnight_mode_number"]
    if "overnight_interval_min" in s:
        try:
            v = int(s["overnight_interval_min"])
        except (ValueError, TypeError):
            raise ValueError("sleep_schedule.overnight_interval_min must be an integer")
        if v < 1:
            raise ValueError("sleep_schedule.overnight_interval_min must be >= 1")
        out["overnight_interval_min"] = v
    return out


# night_idle interval bounds (seconds unless noted). hbt/keepalive allow very long
# values (overnight); acc_off is firmware-clamped 5-1800; cxzt is in minutes.
_NIGHT_IDLE_BOUNDS = {
    "hbt_interval": (5, 86400),
    "keepalive_interval": (5, 86400),
    "cxzt_poll_min": (0, 1440),
    "acc_off_interval": (5, 1800),
    "gps_rst_time": (0, 86400),
}


def clean_night_idle(s):
    """Validate + coerce a night_idle dict (only the keys present). Returns a
    cleaned dict; raises ValueError on any invalid value."""
    if not isinstance(s, dict):
        raise ValueError("night_idle must be an object")
    out = {}
    if "enabled" in s:
        if not isinstance(s["enabled"], bool):
            raise ValueError("night_idle.enabled must be true or false")
        out["enabled"] = s["enabled"]
    for k, (lo, hi) in _NIGHT_IDLE_BOUNDS.items():
        if k in s:
            try:
                v = int(s[k])
            except (ValueError, TypeError):
                raise ValueError(f"night_idle.{k} must be an integer")
            if not (lo <= v <= hi):
                raise ValueError(f"night_idle.{k} must be between {lo} and {hi}")
            out[k] = v
    return out


def event_sleep_schedule(eid):
    """Effective night-sleep schedule for an event: per-event override merged
    over the global default (gt06.json). Returns the merged dict (or None)."""
    if _gt06_listener is None or _event_manager is None:
        return None
    base = dict(getattr(_gt06_listener, "sleep_schedule", {}) or {})
    ev = _event_manager.get_event(eid) or {}
    ovr = ev.get("sleep_schedule") or {}
    base.update({k: v for k, v in ovr.items() if v is not None})
    return base


# Far-future epoch: a manual sleep/wake override with this expiry never
# auto-expires (used when there's no usable schedule = no "morning" to wake into).
SLEEP_OVERRIDE_STICKY = 9999999999


def event_next_window_end(eid):
    """Epoch of the next sleep-window END (the morning wake) for event `eid`, in
    its timezone. Used as the expiry for a manual /admin/sleep so it rejoins the
    morning wake instead of sticking forever. Returns SLEEP_OVERRIDE_STICKY when
    there's no usable schedule, so a manual sleep then persists until changed."""
    sched = event_sleep_schedule(eid)
    if not sched or not sched.get("enabled"):
        return SLEEP_OVERRIDE_STICKY
    # Same usability test as event_sleep_window_active: an invalid or zero-width
    # window has no morning, so a manual sleep stays sticky.
    start = _parse_hhmm(sched.get("start", "22:00"))
    end = _parse_hhmm(sched.get("end", "06:00"))
    if start is None or end is None or start == end:
        return SLEEP_OVERRIDE_STICKY
    ev = (_event_manager.get_event(eid) if _event_manager else None) or {}
    try:
        tz = ZoneInfo(ev.get("timezone", "Australia/Sydney"))
    except Exception:
        tz = ZoneInfo("Australia/Sydney")
    from datetime import timedelta
    now = datetime.now(tz)
    end_dt = now.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
    if end_dt <= now:
        end_dt += timedelta(days=1)
    return end_dt.timestamp()


def _event_sleep_window_state(eid):
    """Resolve event `eid`'s sleep-schedule window in its own timezone. Returns
    {"in_window", "now", "start", "end", "sched"} or None when there's no usable
    (enabled, valid, non-zero-width) window. start > end wraps midnight."""
    sched = event_sleep_schedule(eid)
    if not sched or not sched.get("enabled"):
        return None
    start = _parse_hhmm(sched.get("start", "22:00"))
    end = _parse_hhmm(sched.get("end", "06:00"))
    if start is None or end is None or start == end:
        return None
    ev = _event_manager.get_event(eid) or {}
    try:
        tz = ZoneInfo(ev.get("timezone", "Australia/Sydney"))
    except Exception:
        tz = ZoneInfo("Australia/Sydney")
    now = datetime.now(tz)
    cur = now.hour * 60 + now.minute
    in_window = (start <= cur < end) if start < end else (cur >= start or cur < end)
    return {"in_window": in_window, "now": now, "start": start, "end": end,
            "sched": sched}


def night_idle_enabled(eid=None):
    """True when night idle is on for event `eid`: its sleep_schedule.night_idle if set, else the
    global gt06.json night_idle.enabled. When on, the sleep-schedule window drives long MODE1
    night-idle (our firmware: disconnected sleep), not MODE5."""
    if eid is not None:
        sched = event_sleep_schedule(eid) or {}
        ev = (_event_manager.get_event(eid) or {}) if _event_manager else {}
        if isinstance((ev.get("sleep_schedule") or {}).get("night_idle"), bool):
            return sched["night_idle"]
    ni = getattr(_gt06_listener, "night_idle", None) or {}
    return bool(ni.get("enabled"))


def event_night_idle_active(eid):
    """True when event `eid`'s idle units should use the long NIGHT idle intervals:
    night_idle enabled AND the event is currently inside its sleep-schedule
    window. The window is per-event/timezone, so this is resolved per connection."""
    if _gt06_listener is None or not night_idle_enabled(eid):
        return False
    st = _event_sleep_window_state(eid)
    return bool(st and st["in_window"])


def event_sleep_window_active(eid):
    """MODE5 deep-sleep window: returns (overnight_mode_number,
    overnight_interval_min) when event `eid` is inside its sleep window, else None.
    Disabled entirely when night_idle is enabled — the same window then drives
    long MODE1 night-idle (see event_night_idle_active), not deep-sleep."""
    if _gt06_listener is None or night_idle_enabled(eid):
        return None
    st = _event_sleep_window_state(eid)
    if not st or not st["in_window"]:
        return None
    sched, now, end = st["sched"], st["now"], st["end"]
    try:
        mode = int(sched.get("overnight_mode_number") or _gt06_listener.overnight_mode_number)
        interval = int(sched.get("overnight_interval_min") or _gt06_listener.overnight_interval_min)
    except (TypeError, ValueError):
        mode, interval = 5, 60
    # Never sleep past the wake time: clamp to the minutes left in the window.
    now_sec = now.hour * 3600 + now.minute * 60 + now.second
    interval = _clamp_sleep_interval(now_sec, end, interval)
    if interval is None:
        return None
    return (mode, interval)


def run_sleep_scheduler(event_manager: EventManager, check_interval: int = 60):
    """Apply each event's scheduled night-sleep window to its GT06 fleet.

    At the window start, the event's IDLE units are put into overnight deep
    sleep (MODE5); at the window end they return to race-day idle. ONLY idle
    units are ever touched — an actively-tracked tracker (a sailor still out)
    is never auto-slept, honouring the never-auto-idle rule. Trackers that
    connect mid-window are handled by the login handler via
    get_event_sleep_active. On startup the scheduler only *sleeps* (never wakes)
    so a manual /admin/sleep survives a restart."""
    log("[SLEEP-SCHED] Night scheduler started")
    last = {}        # eid -> bool: last in MODE5 sleep window
    last_night = {}  # eid -> bool: last in night-idle window
    while True:
        try:
            if _gt06_listener is not None:
                for eid in event_manager.list_events():
                    if night_idle_enabled(eid):
                        # Night-idle: at a day↔night window edge, re-reconcile idle
                        # units so the new (long night / short day) intervals apply.
                        active = event_night_idle_active(eid)
                        prev = last_night.get(eid)
                        if prev is None:
                            # Startup: only act if already in the night window
                            # (mirrors the sleep scheduler — no needless day churn).
                            if active:
                                n = _gt06_listener.scheduled_night_idle_apply(eid)
                                if n:
                                    log(f"[SLEEP-SCHED] Event {eid}: startup in night-idle "
                                        f"window → night idle ({n} unit(s))")
                            last_night[eid] = active
                        elif active != prev:
                            n = _gt06_listener.scheduled_night_idle_apply(eid)
                            log(f"[SLEEP-SCHED] Event {eid}: night-idle window "
                                f"{'START → night' if active else 'END → day'} idle "
                                f"({n} unit(s))")
                            last_night[eid] = active
                        last.pop(eid, None)
                    else:
                        # MODE5 deep-sleep schedule (night_idle disabled).
                        params = event_sleep_window_active(eid)  # (mode,int) or None
                        active = params is not None
                        prev = last.get(eid)
                        if prev is None:
                            if active:
                                n = _gt06_listener.scheduled_sleep_apply(
                                    eid, True, params[0], params[1])
                                if n:
                                    log(f"[SLEEP-SCHED] Event {eid}: startup in window "
                                        f"(MODE{params[0]}/{params[1]}min) — slept {n} idle unit(s)")
                            last[eid] = active
                        elif active != prev:
                            if active:
                                n = _gt06_listener.scheduled_sleep_apply(
                                    eid, True, params[0], params[1])
                                log(f"[SLEEP-SCHED] Event {eid}: window START → overnight "
                                    f"MODE{params[0]}/{params[1]}min ({n} unit(s))")
                            else:
                                n = _gt06_listener.scheduled_sleep_apply(eid, False)
                                log(f"[SLEEP-SCHED] Event {eid}: window END → race-idle "
                                    f"({n} unit(s))")
                            last[eid] = active
                        last_night.pop(eid, None)
        except Exception as e:
            log(f"[SLEEP-SCHED] Error: {e}")
        time.sleep(check_interval)


def run_midnight_clearer(event_manager: EventManager, check_interval: int = 60):
    """Background thread to clear tracks at midnight in each event's timezone.

    Checks every `check_interval` seconds if any event has crossed midnight
    in its configured timezone. If so, clears tracks for that event (rotating
    log files so they can still be viewed in track review).
    """
    log(f"[MIDNIGHT] Auto-clear service started (check interval: {check_interval}s)")

    # Track which date we last cleared for each event (to avoid multiple clears)
    last_cleared_date: dict[int, date] = {}
    last_tz: dict[int, str] = {}

    while True:
        try:
            for eid in event_manager.list_events():
                event_info = event_manager.get_event(eid)
                if not event_info:
                    continue
                tz_name = event_info.get('timezone', 'Australia/Sydney')

                try:
                    tz = ZoneInfo(tz_name)
                except Exception:
                    tz = ZoneInfo('Australia/Sydney')

                # Get current date in event's timezone
                now_in_tz = datetime.now(tz)
                today_in_tz = now_in_tz.date()

                # the timezone was changed: its next midnight clears, not the change
                if eid in last_tz and last_tz[eid] != tz_name:
                    last_cleared_date[eid] = today_in_tz
                last_tz[eid] = tz_name

                # Check if we've already cleared for today
                if eid in last_cleared_date and last_cleared_date[eid] >= today_in_tz:
                    continue

                # Check if it's just after midnight (within first check_interval*2 seconds of the day)
                seconds_since_midnight = now_in_tz.hour * 3600 + now_in_tz.minute * 60 + now_in_tz.second
                if seconds_since_midnight < check_interval * 2:
                    # It's just after midnight - clear positions only (not the log file)
                    # DailyLogger already handles switching to a new date-named file
                    tracker = get_event_tracker(eid)
                    if tracker:
                        tracker.clear_positions_only()
                        last_cleared_date[eid] = today_in_tz
                        log(f"[MIDNIGHT] Auto-cleared positions for event {eid} ({event_info.get('name', 'Unknown')}) "
                            f"at midnight {tz_name}")

        except Exception as e:
            tb_lines = traceback.format_exc().strip().split('\n')[-3:]
            log(f"[MIDNIGHT] Error: {e}")
            for tb_line in tb_lines:
                log(f"[MIDNIGHT]   {tb_line}")

        time.sleep(check_interval)


def run_server(port: int, http_port: int | None = None,
               static_dir: Path | None = None,
               manager_password: str | None = None, events_file: Path | None = None,
               gt06_port: int | None = None, gt06_interval: int = 1, gt06_id_prefix: str = "G",
               gt06_config_path: Path | None = None, gt06_log_path: Path | None = None,
               jt808_port: int | None = None, jt808_interval: int = 10, jt808_id_prefix: str = "J",
               jt808_config_path: Path | None = None, jt808_log_path: Path | None = None,
               tracker_log_path: Path | None = None,
):
    """Main server loop (multi-event mode).

    Requires manager_password. Events are managed via events.json (or --events-file).
    Each event has its own data directory under static_dir/{eid}/.
    Per-event admin and tracker passwords are used.
    """
    global _static_dir, _event_manager, _udp_sock, _server_port, _gt06_user_defaults

    if not manager_password:
        log("[ERROR] manager_password is required")
        return
    if not static_dir:
        log("[ERROR] --static-dir is required")
        return
    if not events_file:
        events_file = Path("events.json")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    _udp_sock = sock
    _server_port = port

    log(f"Tracker server listening on UDP port {port}")
    log("Waiting for packets...")

    log(f"[EVENTS] Multi-event mode enabled")
    log(f"[EVENTS] Events file: {events_file}")
    log(f"[EVENTS] HTML directory: {static_dir}")

    _event_manager = EventManager(events_file, static_dir)
    _event_manager.manager_password = manager_password
    _event_manager.on_timezone_change = apply_event_timezone
    _static_dir = static_dir
    _gt06_user_defaults = load_gt06_user_defaults()

    log(f"[EVENTS] Loaded {len(_event_manager.events)} events\n")
    # recycle bins left public by an earlier version move out of the web tree for every event
    # now, not only when an event's tracker is first created
    for _eid in list(_event_manager.events):
        try:
            _dd = _event_manager.get_event_data_dir(int(_eid))
            with course_lock(int(_eid)):
                migrate_public_bin_files(_dd, private_bin_path(_dd, int(_eid)), int(_eid))
        except Exception as e:
            log(f"[EVENT {_eid}] Recycle bin migration failed: {e}")

    # registration data left in the public event dirs by an earlier version moves out
    # of the web tree: every event dir, configured or not
    for _d in sorted(static_dir.iterdir()) if static_dir.is_dir() else []:
        if _d.is_dir() and _d.name.isdigit():
            migrate_public_registrations(_d, int(_d.name))

    # Update postfix virtual aliases from event admin_emails
    try:
        update_postfix_virtual_aliases()
    except Exception as e:
        log(f"[EMAIL] Could not update postfix aliases on startup: {e}")

    if http_port:
        log(f"Multi-event API: http://SERVER:{http_port}/api/events")

    # Start HTTP server if enabled
    if http_port:
        http_thread = threading.Thread(target=run_http_server, args=(http_port,), daemon=True)
        http_thread.start()

    # Start GT06 TCP listener if enabled
    if gt06_port:
        gt06_config = load_gt06_config(gt06_config_path, log_func=log) if gt06_config_path else {"default_eid": 1, "devices": {}}

        def _gt06_get_tracker(eid):
            return get_event_tracker(eid)
        def _gt06_get_event_state(eid):
            return _event_manager.get_event_state(eid) if _event_manager else "idle"
        def _gt06_get_event_state_updated(eid):
            return _event_manager.get_event_state_updated(eid) if _event_manager else 0
        def _gt06_get_event_idle_submode(eid):
            return _event_manager.get_event_idle_submode(eid) if _event_manager else "race"
        global _gt06_listener
        gt06_listener = GT06Listener(gt06_port, gt06_interval, gt06_id_prefix, _gt06_get_tracker, gt06_config,
                                      log_file=gt06_log_path, log_func=log,
                                      save_overrides_func=save_user_overrides,
                                      write_positions_func=write_current_positions,
                                      get_event_state_func=_gt06_get_event_state,
                                      get_event_state_updated_func=_gt06_get_event_state_updated,
                                      get_event_idle_submode_func=_gt06_get_event_idle_submode,
                                      gt06_config_path=gt06_config_path,
                                      get_event_sleep_active_func=event_sleep_window_active,
                                      get_event_night_active_func=event_night_idle_active,
                                      battery_cal_path=(static_dir / "gt06_calibration.json") if static_dir else None)
        _gt06_listener = gt06_listener
        _protocol_listeners.append(gt06_listener)
        gt06_thread = threading.Thread(target=gt06_listener.run, daemon=True, name="gt06-listener")
        gt06_thread.start()

    # Start JT808 TCP listener if enabled
    if jt808_port:
        jt808_config = load_jt808_config(jt808_config_path, log_func=log) if jt808_config_path else {"default_eid": 1, "devices": {}}

        def _jt808_get_tracker(eid):
            return get_event_tracker(eid)
        def _jt808_get_event_state(eid):
            return _event_manager.get_event_state(eid) if _event_manager else None
        def _jt808_get_event_idle_submode(eid):
            return _event_manager.get_event_idle_submode(eid) if _event_manager else "race"
        jt808_listener = JT808Listener(jt808_port, jt808_interval, jt808_id_prefix, _jt808_get_tracker, jt808_config,
                                        log_file=jt808_log_path, log_func=log,
                                        save_overrides_func=save_user_overrides,
                                        write_positions_func=write_current_positions,
                                        get_event_state_func=_jt808_get_event_state,
                                        get_event_idle_submode_func=_jt808_get_event_idle_submode)
        _protocol_listeners.append(jt808_listener)
        jt808_thread = threading.Thread(target=jt808_listener.run, daemon=True, name="jt808-listener")
        jt808_thread.start()

    # Daily log rotation at server-local midnight. Rotated files land in
    # old_logs/ alongside the source file, named "<base>.<YYYY-MM-DD>".
    rotator = LogRotator()
    if tracker_log_path:
        tlp = Path(tracker_log_path)
        def _rotate_tracker(date_str, _p=tlp):
            archive = _unique_archive_path(_p.parent, _p.name, date_str)
            if rotate_copytruncate(_p, archive):
                log(f"[ROTATE] {_p} -> {archive}")
        rotator.register(_rotate_tracker)
    if gt06_port and gt06_log_path:
        glp = Path(gt06_log_path)
        def _rotate_gt06(date_str, _p=glp, _l=gt06_listener):
            archive = _unique_archive_path(_p.parent, _p.name, date_str)
            _l.rotate_log_to(archive)
            log(f"[ROTATE] {_p} -> {archive}")
        rotator.register(_rotate_gt06)
    if jt808_port and jt808_log_path:
        jlp = Path(jt808_log_path)
        def _rotate_jt808(date_str, _p=jlp, _l=jt808_listener):
            archive = _unique_archive_path(_p.parent, _p.name, date_str)
            _l.rotate_log_to(archive)
            log(f"[ROTATE] {_p} -> {archive}")
        rotator.register(_rotate_jt808)
    threading.Thread(target=rotator.run, daemon=True, name="log-rotator").start()

    # Start background summary/compressor for each event
    for eid in _event_manager.list_events():
        event_log_dir = _event_manager.get_event_data_dir(eid) / "logs"
        if event_log_dir.exists():
            summary_thread = threading.Thread(
                target=run_summary_generator,
                args=(event_log_dir,),
                daemon=True,
                name=f"summary-{eid}"
            )
            summary_thread.start()

            compressor_thread = threading.Thread(
                target=run_log_compressor,
                args=(event_log_dir,),
                daemon=True,
                name=f"compressor-{eid}"
            )
            compressor_thread.start()

    # Start midnight track clearer
    midnight_thread = threading.Thread(
        target=run_midnight_clearer,
        args=(_event_manager,),
        daemon=True,
        name="midnight-clearer"
    )
    midnight_thread.start()

    # Start the scheduled night-sleep service (only runs effectively when a
    # sleep schedule is enabled globally or per-event).
    if _gt06_listener is not None:
        sleep_sched_thread = threading.Thread(
            target=run_sleep_scheduler,
            args=(_event_manager,),
            daemon=True,
            name="sleep-scheduler"
        )
        sleep_sched_thread.start()

    try:
        while True:
            # Increased buffer size to 4096 to handle 1Hz mode packets with 10 positions
            data, addr = sock.recvfrom(4096)
            recv_time = time.time()
            client_ip = addr[0]

            try:
                packet = json.loads(data.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                log(f"[{addr[0]}:{addr[1]}] Invalid packet: {e}")
                continue

            # Wrap processing in try/except to prevent crash on bad data
            try:
                # Sanitize packet inputs
                packet = sanitize_tracker_packet(packet)

                # Extract fields with defaults
                sailor_id = packet.get("id", "???")
                seq = packet.get("sq", 0)
                ts = packet.get("ts", 0)
                speed = packet.get("spd", 0.0)
                heading = packet.get("hdg", 0)
                assist = packet.get("ast", False)
                battery = packet.get("bat", -1)
                charging = packet.get("chg")  # Charging status (optional boolean)
                signal = packet.get("sig", -1)
                heart_rate = packet.get("hr")  # Heart rate in bpm (optional, from Wear OS)
                role = packet.get("role", "sailor")
                version = packet.get("ver", "?")
                flags = packet.get("flg", {})
                battery_drain_rate = packet.get("bdr")  # Battery drain rate %/hr
                os_version = packet.get("os")  # OS version string (optional)
                horizontal_accuracy = packet.get("hac")  # Horizontal accuracy in meters (optional)
                nsats = packet.get("nsats")  # Number of GPS satellites (optional)
                stopped = packet.get("stopped", False)  # User deliberately stopped tracking
                idle = packet.get("idle", False)  # Idle heartbeat (no GPS)
                device_id = packet.get("did")  # Stable device identifier (optional)

                # Extract event ID (default to 1 for backwards compatibility)
                eid = packet.get("eid", 1)

                # Check for 1Hz array format vs old single position format
                pos_array = packet.get("pos")  # [[ts, lat, lon], ...]
                if pos_array and isinstance(pos_array, list) and len(pos_array) > 0:
                    # New 1Hz array format - use last position for live display
                    last_pos = pos_array[-1]
                    lat = last_pos[1] if len(last_pos) > 1 else 0.0
                    lon = last_pos[2] if len(last_pos) > 2 else 0.0
                    # Use timestamp from last position
                    ts = last_pos[0] if len(last_pos) > 0 else ts
                else:
                    # Old single position format (backwards compatible)
                    lat = packet.get("lat", 0.0)
                    lon = packet.get("lon", 0.0)

                # Look up event and check per-event password
                event = _event_manager.get_event(eid)
                if not event:
                    log(f"[UDP] Event {eid} not found for {sailor_id}")
                    error_ack = json.dumps({"ack": seq, "ts": int(recv_time), "error": "event", "msg": f"Event {eid} not found"}).encode("utf-8")
                    sock.sendto(error_ack, addr)
                    continue
                if event.get('archived'):
                    log(f"[UDP] Event {eid} is archived, rejecting {sailor_id}")
                    error_ack = json.dumps({"ack": seq, "ts": int(recv_time), "error": "event", "msg": f"Event {eid} is archived"}).encode("utf-8")
                    sock.sendto(error_ack, addr)
                    continue

                # Check per-event tracker password
                event_tracker_pwds = event.get('tracker_password', [])
                if event_tracker_pwds:
                    if is_rate_limited(client_ip, sailor_id):
                        log(f"[UDP] Auth rate-limited for {sailor_id} from {client_ip}")
                        error_ack = json.dumps({"ack": seq, "ts": int(recv_time), "error": "auth", "msg": "Invalid password"}).encode("utf-8")
                        sock.sendto(error_ack, addr)
                        continue
                    packet_pwd = packet.get("pwd", "")
                    if packet_pwd not in event_tracker_pwds:
                        record_failed_auth(client_ip, sailor_id)
                        # Log length only (not the value) — see HTTP path.
                        log(f"[UDP] Auth failed for {sailor_id} (event {eid}) from {client_ip} pwd_len={len(packet_pwd)}")
                        error_ack = json.dumps({"ack": seq, "ts": int(recv_time), "error": "auth", "msg": "Invalid password"}).encode("utf-8")
                        sock.sendto(error_ack, addr)
                        continue

                # Record client address for proactive command sending
                _client_addrs[f"{eid}:{sailor_id}"] = addr

                # Get or create the event tracker
                event_tracker = get_event_tracker(eid)
                if not event_tracker:
                    log(f"[UDP] ERROR: Could not get tracker for event {eid}")
                    error_ack = json.dumps({"ack": seq, "ts": int(recv_time), "error": "server", "msg": "Could not initialize event tracker"}).encode("utf-8")
                    sock.sendto(error_ack, addr)
                    continue

                # Send ACK with event name and assist status
                event_name = event.get('name', f'Event {eid}')
                assist_enabled = event.get('assist_enabled', True)
                ack_data = {"ack": seq, "ts": int(recv_time), "event": event_name}
                if not assist_enabled:
                    ack_data["assist"] = False

                # Include effective role (admin override or self-reported)
                override = get_user_override(event_tracker.user_overrides, sailor_id, device_id)
                ack_data["eRole"] = override.get("role", role) if override else role

                # Always include idle_interval so idle clients receive idle=0 when disabled
                idle_interval = event.get('idle_interval', 0)
                ack_data["idle"] = idle_interval

                # Check if any sailor has active assist (for support boat alerts)
                any_assist = any(
                    pos.get('ast', False)
                    for sid, pos in event_tracker.position_tracker.current_positions.items()
                    if _effective_role(event_tracker.user_overrides, sid, pos) == 'sailor'
                )
                if any_assist:
                    ack_data["any_assist"] = True

                # Check for pending command
                cmd_key = f"{eid}:{sailor_id}"
                if cmd_key in _pending_commands:
                    cmd, queued_time, expiry = _pending_commands[cmd_key]
                    if recv_time - queued_time < expiry:
                        ack_data["cmd"] = cmd
                        log(f"[UDP] Sending {cmd} command to {sailor_id} (event {eid})")
                    del _pending_commands[cmd_key]

                ack = json.dumps(ack_data).encode("utf-8")
                sock.sendto(ack, addr)

                # Clear assist flag if assist is disabled for this event
                if not assist_enabled:
                    assist = False

                # Process through event tracker
                event_tracker.process_position(
                    sailor_id=sailor_id,
                    lat=lat,
                    lon=lon,
                    speed=speed,
                    heading=heading,
                    ts=ts,
                    assist=assist,
                    battery=battery,
                    signal=signal,
                    role=role,
                    version=version,
                    flags=flags,
                    src_ip=client_ip,
                    source="UDP",
                    battery_drain_rate=battery_drain_rate,
                    heart_rate=heart_rate,
                    os_version=os_version,
                    horizontal_accuracy=horizontal_accuracy,
                    nsats=nsats,
                    pos_array=pos_array,
                    stopped=stopped,
                    idle=idle,
                    charging=charging,
                    sq=seq,
                    did=device_id
                )

            except Exception as e:
                tb_lines = traceback.format_exc().strip().split('\n')[-3:]
                log(f"[UDP] Error from {client_ip}: {e}")
                for tb_line in tb_lines:
                    log(f"[UDP]   {tb_line}")
                continue

    except KeyboardInterrupt:
        log("Shutting down...")
    finally:
        sock.close()


def load_settings(settings_file: Path = Path("settings.json")) -> dict:
    """Load settings from settings.json if it exists."""
    defaults = {
        "port": 41234,
        "static_dir": "html",
        "events_file": "events.json",
        "manager_password": None,
        "admin_password": None,
        "tracker_password": None,
        "log_dir": "logs",
        "users_file": "users.json",
        "course_file": "course.json",
        "http_port": None,
        "no_http": False,
        "no_track_logs": False,
        "gt06_port": None,
        "gt06_interval": 1,
        "gt06_id_prefix": "G",
        "gt06_config": "gt06.json",
        "gt06_log": "gt06.log",
        "tracker_log": None,
        "simbase_api_key": None,
    }

    if settings_file.exists():
        try:
            with open(settings_file) as f:
                file_settings = json.load(f)
            defaults.update(file_settings)
            log(f"Loaded settings from {settings_file}")
        except Exception as e:
            log(f"Warning: Could not load {settings_file}: {e}")

    return defaults


def main():
    # Load settings from settings.json first (if exists)
    settings = load_settings()

    parser = argparse.ArgumentParser(
        description="Windsurfer Tracker UDP Server",
        epilog="Settings can also be specified in settings.json. Command line args override file settings."
    )
    parser.add_argument(
        "-p", "--port",
        type=int,
        default=None,
        help=f"UDP port to listen on (default: {settings['port']})"
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=None,
        help="HTTP port for admin API (default: same as UDP port)"
    )
    parser.add_argument(
        "--no-http",
        action="store_true",
        default=None,
        help="Disable HTTP admin API"
    )
    parser.add_argument(
        "--static-dir",
        type=Path,
        default=None,
        help=f"Directory to serve static files from (default: {settings['static_dir']})"
    )
    parser.add_argument(
        "--manager-password",
        type=str,
        default=None,
        help="Manager password for multi-event mode (enables event management)"
    )
    parser.add_argument(
        "--events-file",
        type=Path,
        default=None,
        help=f"Events configuration file (default: {settings['events_file']})"
    )
    parser.add_argument(
        "--gt06-port",
        type=int,
        default=None,
        help="TCP port for GT06 GPS tracker protocol (disabled if not set)"
    )
    parser.add_argument(
        "--gt06-interval",
        type=int,
        default=None,
        help="GT06 location reporting interval in seconds (default: 1)"
    )
    parser.add_argument(
        "--gt06-id-prefix",
        type=str,
        default=None,
        help="Prefix for GT06 sailor IDs (default: G)"
    )
    parser.add_argument(
        "--gt06-config",
        type=Path,
        default=None,
        help="GT06 device config file for IMEI-to-event mapping (default: gt06.json)"
    )
    parser.add_argument(
        "--gt06-log",
        type=Path,
        default=None,
        help="GT06 binary packet log file (default: gt06.log)"
    )
    parser.add_argument(
        "--jt808-port",
        type=int,
        default=None,
        help="TCP port for JT808 GPS tracker protocol (disabled if not set)"
    )
    parser.add_argument(
        "--jt808-interval",
        type=int,
        default=None,
        help="JT808 location reporting interval in seconds (default: 10)"
    )
    parser.add_argument(
        "--jt808-id-prefix",
        type=str,
        default=None,
        help="Prefix for JT808 sailor IDs (default: J)"
    )
    parser.add_argument(
        "--jt808-config",
        type=Path,
        default=None,
        help="JT808 device config file for IMEI-to-event mapping (default: jt808.json)"
    )
    parser.add_argument(
        "--jt808-log",
        type=Path,
        default=None,
        help="JT808 binary packet log file (default: jt808.log)"
    )
    parser.add_argument(
        "--tracker-log",
        type=Path,
        default=None,
        help="Path to tracker.log (systemd stdout redirect target). If set, "
             "it is rotated daily via copytruncate alongside the protocol logs."
    )
    parser.add_argument(
        "--log-http",
        action="store_true",
        default=None,
        help="Log every HTTP request (off by default; the routine [HTTP] lines are high-volume)."
    )
    parser.add_argument(
        "--signon-shared-dir",
        type=Path,
        default=None,
        help="Folder of shared sign-on lists (<name>.csv, e.g. WCAA.csv) offered in every event "
             "(default: shared_lists beside signon.py)"
    )
    parser.add_argument(
        "--log-compress",
        action="store_true",
        default=None,
        help="Log routine [COMPRESS] status each cycle (off by default; errors are always logged)."
    )

    args = parser.parse_args()

    # Routine [HTTP]/[COMPRESS] chatter is off unless explicitly enabled (CLI or settings.json).
    global LOG_HTTP, LOG_COMPRESS
    LOG_HTTP = args.log_http if args.log_http is not None else settings.get('log_http', False)
    LOG_COMPRESS = args.log_compress if args.log_compress is not None else settings.get('log_compress', False)

    shared = args.signon_shared_dir or settings.get('signon_shared_dir')
    if shared:
        signon.SHARED_LISTS_DIR = Path(shared)
    # Merge: command line args override settings.json, which overrides built-in defaults
    port = args.port if args.port is not None else settings['port']
    static_dir = Path(args.static_dir) if args.static_dir else (Path(settings['static_dir']) if settings['static_dir'] else None)
    events_file = Path(args.events_file) if args.events_file else Path(settings['events_file'])
    manager_password = args.manager_password if args.manager_password else settings['manager_password']

    no_http = args.no_http if args.no_http is not None else settings.get('no_http', False)
    http_port_setting = args.http_port if args.http_port else settings.get('http_port')
    http_port = None if no_http else (http_port_setting or port)

    # manager_password is required when HTTP is enabled
    if http_port and not manager_password:
        parser.error("manager_password is required when HTTP is enabled (use no_http: true to disable)")
    if manager_password and http_port is None:
        parser.error("manager_password requires HTTP to be enabled")

    # GT06 settings
    gt06_port = args.gt06_port if args.gt06_port is not None else settings.get('gt06_port')
    gt06_interval = args.gt06_interval if args.gt06_interval is not None else settings.get('gt06_interval', 1)
    gt06_id_prefix = args.gt06_id_prefix if args.gt06_id_prefix is not None else settings.get('gt06_id_prefix', 'G')
    gt06_config_path = args.gt06_config if args.gt06_config is not None else Path(settings.get('gt06_config', 'gt06.json'))
    gt06_log_path = args.gt06_log if args.gt06_log is not None else Path(settings.get('gt06_log', 'gt06.log'))

    # JT808 settings
    jt808_port = args.jt808_port if args.jt808_port is not None else settings.get('jt808_port')
    jt808_interval = args.jt808_interval if args.jt808_interval is not None else settings.get('jt808_interval', 10)
    jt808_id_prefix = args.jt808_id_prefix if args.jt808_id_prefix is not None else settings.get('jt808_id_prefix', 'J')
    jt808_config_path = args.jt808_config if args.jt808_config is not None else Path(settings.get('jt808_config', 'jt808.json'))
    jt808_log_path = args.jt808_log if args.jt808_log is not None else Path(settings.get('jt808_log', 'jt808.log'))
    _tracker_log_setting = args.tracker_log if args.tracker_log is not None else settings.get('tracker_log')
    tracker_log_path = Path(_tracker_log_setting) if _tracker_log_setting else None

    global _simbase_api_key
    _simbase_api_key = resolve_simbase_api_key(settings.get('simbase_api_key'))
    if _simbase_api_key:
        log("SimBase SIM management enabled")

    run_server(port,
               http_port=http_port,
               static_dir=static_dir,
               manager_password=manager_password,
               events_file=events_file,
               gt06_port=gt06_port, gt06_interval=gt06_interval,
               gt06_id_prefix=gt06_id_prefix,
               gt06_config_path=gt06_config_path,
               gt06_log_path=gt06_log_path,
               jt808_port=jt808_port, jt808_interval=jt808_interval,
               jt808_id_prefix=jt808_id_prefix,
               jt808_config_path=jt808_config_path,
               jt808_log_path=jt808_log_path,
               tracker_log_path=tracker_log_path)


if __name__ == "__main__":
    main()
