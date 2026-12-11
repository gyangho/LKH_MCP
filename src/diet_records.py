"""Isolated personal diet repository. Callers supply a verified server-owned binding."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
import uuid
from contextlib import closing, contextmanager
from decimal import Decimal, localcontext
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

from diet_assets import SCHEMA_SQL


class DietError(Exception):
    """Safe to translate to a tool error without printing a payload or SQLite exception."""

    def __init__(self, code, field=None):
        self.code = code
        self.field = field
        super().__init__(code)


KST = timezone(timedelta(hours=9))
MAX_BYTES = 1024 * 1024
BODY_METRICS = ("weight_kg", "skeletal_muscle_kg", "fat_mass_kg", "fat_percent",
                "lean_weight_kg", "bmi", "basal_kcal", "visceral_index", "abdominal_fat_ratio", "waist_cm")
READS = {
    "diet_get_meals": "meal", "diet_get_exercises": "exercise",
    "diet_get_body_measurements": "body", "diet_get_daily_activity": "activity",
    "diet_get_sleep": "sleep", "diet_get_health_notes": "note",
    "diet_get_weekly_menu": "menu", "diet_get_profile": "profile", "diet_get_goals": "goal",
}
WRITES = {
    "diet_save_meal": "meal", "diet_save_exercise": "exercise",
    "diet_save_body_measurement": "body", "diet_save_sleep": "sleep",
    "diet_save_health_note": "note", "diet_save_weekly_menu": "menu",
    "diet_upsert_daily_activity": "activity", "diet_update_profile": "profile",
    "diet_update_goals": "goal", "diet_update_meal": "meal", "diet_update_body_measurement": "body",
}


def encoded(obj):
    try:
        return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (ValueError, OverflowError, UnicodeError, RecursionError, TypeError):
        raise DietError("VALIDATION") from None


def key_text(value, field):
    if (not isinstance(value, str) or not value.strip() or len(value) > 100
            or not all(ch.isprintable() for ch in value)):
        raise DietError("VALIDATION", field)
    return value


def today():
    return datetime.now(KST).date().isoformat()


def instant(value, field):
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            raise ValueError
        ts = ts.astimezone(timezone.utc)
        day = ts.astimezone(KST).date().isoformat()
        # Keep every significant fractional digit. datetime only retains microseconds.
        fraction = re.search(r"[Tt]\d\d:\d\d:\d\d\.(\d+)", value)
        digits = (fraction[1] if fraction else "").rstrip("0").ljust(6, "0")
        whole = ts.isoformat(timespec="seconds").removesuffix("+00:00")
        return f"{whole}.{digits}Z", day
    except (TypeError, AttributeError, ValueError, OverflowError):
        raise DietError("VALIDATION", field) from None


def day_date(value, field):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except (ValueError, TypeError):
        raise DietError("VALIDATION", field) from None


def check_values(obj, field="data"):
    if isinstance(obj, dict):
        if "origin" in obj and "value" in obj:
            known = [obj[k] for k in ("min", "value", "max") if obj.get(k) is not None]
            if known != sorted(known) or (obj["origin"] == "ai_estimate" and not (obj.get("basis") or "").strip()):
                raise DietError("VALIDATION", field)
        for name, child in obj.items():
            check_values(child, name)
    elif isinstance(obj, list):
        for child in obj:
            check_values(child, field)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if obj < 0 or (isinstance(obj, float) and not math.isfinite(obj)):
            raise DietError("VALIDATION", field)


def check_meal(data):
    seen = set()
    for food in data["items"]:
        item_id = key_text(food["item_id"], "item_id")
        if item_id in seen:
            raise DietError("VALIDATION", "item_id")
        seen.add(item_id)
        served, left, eaten = (food.get(k) for k in ("served_qty", "left_qty", "eaten_qty"))
        if any(x is not None for x in (served, left, eaten)) and not (food.get("unit") or "").strip():
            raise DietError("VALIDATION", "unit")
        if served is not None:
            if any(x is not None and x > served for x in (left, eaten)):
                raise DietError("VALIDATION", "served_qty")
            if left is not None:
                if eaten is None:
                    food["eaten_qty"] = served - left
                elif not math.isclose(eaten, served - left, rel_tol=1e-12, abs_tol=1e-12):
                    raise DietError("VALIDATION", "eaten_qty")


def normalize(kind, data, profile_day=None):
    """Derive indexes and canonical payload after structural contract validation."""
    raw = encoded(data)
    if len(raw) > MAX_BYTES:
        raise DietError("LIMIT")
    data = json.loads(raw)
    check_values(data)
    event = device = end_day = None
    day = data.get("day")
    if day is not None:
        day_date(day, "day")
    if kind in ("meal", "exercise", "body"):
        field = "started_at" if kind == "exercise" else "at"
        if data.get(field) is not None:
            event, local_day = instant(data[field], field)
            if day is not None and day != local_day:
                raise DietError("VALIDATION", "day")
            data[field], day = event, local_day
    if kind == "profile":
        day = profile_day or today()
        age, birth, as_of = (data.get(k) for k in ("age_years", "birth_year", "age_as_of"))
        if (age is None) != (as_of is None):
            raise DietError("VALIDATION", "age_as_of")
        if as_of is not None:
            year = day_date(as_of, "age_as_of").year
            if birth is not None and age not in (year - birth, year - birth - 1):
                raise DietError("VALIDATION", "birth_year")
    elif kind == "goal":
        day = data["effective_from"]
        day_date(day, "effective_from")
    elif kind == "meal":
        check_meal(data)
    elif kind == "body":
        device = key_text(data["device_key"], "device_key")
        if not any(any((data.get(k) or {}).get(v) is not None for v in ("value", "min", "max"))
                   for k in BODY_METRICS):
            raise DietError("VALIDATION", "data")
        if any(v is not None and v > 100 for v in ((data.get("fat_percent") or {}).get(k)
                                                    for k in ("value", "min", "max"))):
            raise DietError("VALIDATION", "fat_percent")
    elif kind == "exercise":
        if data.get("mean_bpm") is not None and data.get("max_bpm") is not None and data["mean_bpm"] > data["max_bpm"]:
            raise DietError("VALIDATION", "max_bpm")
    elif kind == "activity":
        if data.get("active_kcal") is not None and data.get("total_kcal") is not None and data["active_kcal"] > data["total_kcal"]:
            raise DietError("VALIDATION", "total_kcal")
    elif kind == "sleep":
        data["start"], _ = instant(data["start"], "start")
        event, day = instant(data["end"], "end")
        data["end"] = event
        start = data["start"]
        if start[:-1] >= event[:-1]:
            raise DietError("VALIDATION", "end")
        asleep = data.get("asleep_min")
        if asleep is not None:
            whole = datetime.fromisoformat(event[:19]) - datetime.fromisoformat(start[:19])
            with localcontext() as context:
                context.prec = max(len(event), len(start), len(str(asleep))) + 32
                seconds = Decimal(whole.days * 86400 + whole.seconds)
                seconds += Decimal("0" + event[19:-1]) - Decimal("0" + start[19:-1])
                if Decimal(str(asleep)) * 60 > seconds:
                    raise DietError("VALIDATION", "asleep_min")
    elif kind == "note":
        if data.get("active_until") is not None and day_date(data["active_until"], "active_until").isoformat() < day:
            raise DietError("VALIDATION", "active_until")
    elif kind == "menu":
        day, end_day = data["start"], data["end"]
        days = (day_date(end_day, "end") - day_date(day, "start")).days + 1
        entries = [item["day"] for item in data["days"]]
        if not 1 <= days <= 7 or len(set(entries)) != len(entries) or any(not day <= d <= end_day for d in entries):
            raise DietError("VALIDATION", "days")
    else:
        raise DietError("VALIDATION", "kind")
    return data, day, end_day or day, event, device


def public(row):
    return {key: row[key] for key in ("id", "revision", "source", "source_key", "data")}


def period(args, *, unbounded=False):
    first, last = args.get("from"), args.get("to")
    if first is None and last is None:
        if unbounded:
            return None, None
        end = datetime.now(KST).date()
        return (end - timedelta(days=6)).isoformat(), end.isoformat()
    if first is None or last is None:
        raise DietError("VALIDATION", "from")
    delta = (day_date(last, "to") - day_date(first, "from")).days
    if delta < 0:
        raise DietError("VALIDATION", "to")
    if delta >= 366:
        raise DietError("LIMIT", "to")
    return first, last

class Session:
    def __init__(self, conn, store):
        self._conn = conn
        self.store = store

    def _find(self, extra="", params=()):
        sql = """SELECT id, revision, source, source_key, payload, day_kst, end_day_kst,
                        event_utc, device_key, kind
                 FROM record WHERE owner_id=? """ + extra + " ORDER BY day_kst,id"
        rows = []
        for row in self._conn.execute(sql, (self.store.owner, *params)):
            item = dict(row)
            item["data"] = json.loads(item.pop("payload"))
            rows.append(item)
        return rows

    def rows(self, kind, start=None, end=None):
        where, params = ["AND kind=?"], [kind]
        if start is not None:
            where.append("AND end_day_kst>=?")
            params.append(start)
        if end is not None:
            where.append("AND day_kst<=?")
            params.append(end)
        return self._find(" ".join(where), params)

    def lookup(self, kind, source, source_key):
        return next(iter(self._find("AND kind=? AND source=? AND source_key=?", (kind, source, source_key))), None)

    def version(self):
        return self._conn.execute("SELECT count(*) FROM revision_history WHERE owner_id=?",
                                  (self.store.owner,)).fetchone()[0]

    def backup_to(self, connection, max_bytes=None):
        """Copy a pinned single-owner read snapshot to the operator-supplied destination."""
        if not self._conn.execute("PRAGMA query_only").fetchone()[0]:
            raise DietError("UNAVAILABLE")
        if self._conn.execute("SELECT count(*) FROM owner").fetchone()[0] != 1:
            raise DietError("FORBIDDEN")
        if max_bytes is not None:
            pages = self._conn.execute("PRAGMA page_count").fetchone()[0]
            size = self._conn.execute("PRAGMA page_size").fetchone()[0]
            if type(max_bytes) is not int or pages * size > max_bytes:
                raise DietError("LIMIT")
        self._conn.backup(connection)

    def receipt(self, request_key, digest):
        row = self._conn.execute("SELECT request_digest,result_meta FROM request_receipt WHERE owner_id=? AND request_key=?",
                                 (self.store.owner, key_text(request_key, "request_key"))).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(row[0], digest):
            raise DietError("CONFLICT", "request_key")
        return json.loads(row[1])

    def save_receipt(self, request_key, digest, meta):
        self._conn.execute("INSERT INTO request_receipt(owner_id,request_key,request_digest,result_meta) VALUES (?,?,?,?)",
                           (self.store.owner, key_text(request_key, "request_key"), digest, encoded(meta).decode()))

    def page(self, name, args, rows, key, *, take_at_most=None):
        limit = args.get("limit", 30)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise DietError("LIMIT", "limit")
        if take_at_most is not None:
            if type(take_at_most) is not int or take_at_most < 1:
                raise DietError("LIMIT")
            limit = min(limit, take_at_most)
        filters = {k: v for k, v in args.items() if k != "cursor"}
        binding = hashlib.sha256(encoded([self.store.owner, name, filters, self.version()])).hexdigest()
        last = None
        if args.get("cursor") is not None:
            try:
                token = args["cursor"]
                if len(token) > 2048 or "=" in token:
                    raise ValueError
                raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
                if base64.urlsafe_b64encode(raw).decode().rstrip("=") != token:
                    raise ValueError
                signature, message = raw[:32], raw[32:]
                if not hmac.compare_digest(signature, hmac.digest(self.store.signing_key, b"diet-page-v1:" + message, "sha256")):
                    raise ValueError
                bound, last_key = json.loads(message)
                if bound != binding or not isinstance(last_key, list):
                    raise ValueError
                last = tuple(last_key)
            except (ValueError, TypeError, UnicodeError, binascii.Error):
                raise DietError("INVALID_CURSOR", "cursor") from None
        items = []
        for row in rows:
            if last is not None and tuple(key(row)) <= last:
                continue
            if len(items) == limit:
                msg = encoded([binding, tuple(key(items[-1]))])
                sig = hmac.digest(self.store.signing_key, b"diet-page-v1:" + msg, "sha256")
                return items, base64.urlsafe_b64encode(sig + msg).decode().rstrip("=")
            items.append(row)
        return items, None

    def put(self, kind, source, source_key, data, expected_revision=None, reason="import"):
        key_text(source, "source")
        key_text(source_key, "source_key")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
            raise DietError("VALIDATION", "reason")
        old = self.lookup(kind, source, source_key)
        payload, day, end_day, event, device = normalize(kind, data, old["day_kst"] if old else None)
        rev = old["revision"] if old else 0
        if expected_revision is not None and expected_revision != rev:
            raise DietError("CONFLICT", "expected_revision")
        if old and payload == old["data"]:
            return {"id": old["id"], "revision": rev, "outcome": "unchanged"}
        if old and (expected_revision is None or kind == "goal"):
            raise DietError("CONFLICT", "source_key")
        if rev >= 1000000:
            raise DietError("LIMIT", "revision")
        if kind == "activity" and old and old["day_kst"] != day:
            raise DietError("CONFLICT", "day")
        row_id = old["id"] if old else uuid.uuid4().hex
        if kind == "menu":
            if any(row["id"] != row_id for row in self.rows(kind, day, end_day)):
                raise DietError("CONFLICT", "days")
        if kind == "sleep":
            overlap = self._conn.execute("""
                SELECT 1 FROM record WHERE owner_id=? AND kind='sleep' AND id<>?
                AND rtrim(event_utc,'Z')>? AND rtrim(json_extract(payload,'$.start'),'Z')<? LIMIT 1""",
                (self.store.owner, row_id, payload["start"][:-1], event[:-1])).fetchone()
            if overlap:
                raise DietError("CONFLICT", "start")
        now = datetime.now(timezone.utc).isoformat()
        text_data = encoded(payload).decode()
        try:
            if old:
                self._conn.execute("""UPDATE record SET day_kst=?,end_day_kst=?,event_utc=?,device_key=?,
                    revision=?,payload=?,updated_utc=? WHERE owner_id=? AND id=? AND revision=?""",
                    (day, end_day, event, device, rev + 1, text_data, now, self.store.owner, row_id, rev))
            else:
                self._conn.execute("""INSERT INTO record
                    (day_kst,end_day_kst,event_utc,device_key,revision,payload,updated_utc,owner_id,id,kind,source,source_key)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (day, end_day, event, device, 1, text_data, now, self.store.owner, row_id, kind, source, source_key))
            self._conn.execute("""INSERT INTO revision_history
                (owner_id,record_id,revision,before_payload,after_payload,reason,changed_utc)
                VALUES (?,?,?,?,?,?,?)""",
                (self.store.owner, row_id, rev + 1, encoded(old["data"]).decode() if old else None, text_data, reason, now))
        except sqlite3.IntegrityError:
            raise DietError("CONFLICT") from None
        return {"id": row_id, "revision": rev + 1, "outcome": "updated" if old else "created"}

    def read(self, name, args):
        kind = READS[name]
        if kind == "profile":
            rows = self.rows(kind)
            return public(rows[0]) if rows else None
        start, end = period(args, unbounded=kind == "goal")
        rows = self.rows(kind, start, end)
        if args.get("device_key") is not None:
            rows = [row for row in rows if row["device_key"] == args["device_key"]]
        # Bind resolved defaults too so a cursor cannot cross KST midnight silently.
        filters = dict(args, **{"from": start, "to": end})
        if kind == "goal":
            filters["as_of"] = args.get("as_of") or today()
        items, cursor = self.page(name, filters, rows, lambda row: (row["day_kst"], row["id"]))
        items = [public(row) for row in items]
        if kind == "goal":
            active = self.rows(kind, end=filters["as_of"])
            return {"active": public(active[-1]) if active else None, "history": items, "next_cursor": cursor}
        return {"items": items, "next_cursor": cursor}

    def write(self, name, args):
        kind = WRITES[name]
        key = key_text(args["request_key"], "request_key")
        # Normalized representations of equivalent offset timestamps share a request digest.
        data = normalize(kind, args["data"])[0]
        digest = hashlib.sha256(encoded([name, dict(args, data=data)])).hexdigest()
        replay = self.receipt(key, digest)
        if replay is not None:
            return replay
        expected = args.get("expected_revision")
        if "id" in args:
            existing = self._find("AND kind=? AND id=?", (kind, key_text(args["id"], "id")))
            if not existing:
                raise DietError("NOT_FOUND", "id")
            source, source_key = existing[0]["source"], existing[0]["source_key"]
        elif kind in ("activity", "profile"):
            existing = self.rows(kind, data.get("day"), data.get("day"))
            if existing:
                source, source_key = existing[0]["source"], existing[0]["source_key"]
            else:
                source, source_key = "server", data.get("day", "profile")
        else:
            source, source_key = args["source"], args["source_key"]
        result = self.put(kind, source, source_key, data, expected, args.get("reason", data.get("reason", "create")))
        self.save_receipt(key, digest, result)
        return result

class DietStore:
    def __init__(self, path, owner, signing_key):
        self.path = Path(path)
        if not self.path.is_absolute() or ".." in self.path.parts:
            raise DietError("UNAVAILABLE")
        self.owner = key_text(owner, "owner")
        if not isinstance(signing_key, bytes) or len(signing_key) < 32:
            raise DietError("UNAVAILABLE")
        self.signing_key = signing_key
        self._check_path()

    def _check_path(self):
        path = self.path
        management = Path(os.environ.get("MCP_DB_PATH") or "data/mcp.sqlite3").expanduser().resolve()
        try:
            if path.resolve() == management or path.name.lower().endswith(("-shm", "-wal", "-journal")):
                raise DietError("UNAVAILABLE")
            parents = [path, *path.parents]
            companions = [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
            for item in [*parents, *companions]:
                try:
                    info = item.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise DietError("UNAVAILABLE")
                if item == path or item in companions:
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise DietError("UNAVAILABLE")
                    if os.name == "posix" and stat.S_IMODE(info.st_mode) & 0o077:
                        raise DietError("UNAVAILABLE")
            if not path.parent.is_dir():
                raise DietError("UNAVAILABLE")
            if os.name == "posix" and path.parent.stat().st_mode & 0o022:
                raise DietError("UNAVAILABLE")
        except (OSError, RuntimeError):
            raise DietError("UNAVAILABLE") from None

    def _connect(self, mode, immutable=False):
        self._check_path()
        uri = self.path.as_uri() + "?mode=" + mode + ("&immutable=1" if immutable else "")
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _prepare(self, conn):
        # Keep the owner provision and schema installation in the same initial transaction.
        ddl, sep, trailing = SCHEMA_SQL.rpartition("COMMIT;")
        if not sep or trailing.strip():
            raise DietError("UNAVAILABLE")
        conn.executescript(ddl)
        conn.execute("INSERT INTO owner (id,binding_ref) VALUES (?,?)", (self.owner, self.owner))
        conn.commit()

    def _verify(self, conn):
        if [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")] != [1]:
            raise DietError("UNAVAILABLE")
        if not conn.execute("SELECT 1 FROM owner WHERE id=? AND binding_ref=?",
                            (self.owner, self.owner)).fetchone():
            raise DietError("FORBIDDEN")

    def initialize(self):
        """Explicit operator provisioning for a private directory. Ordinary calls never create a database."""
        self._check_path()
        try:
            if self.path.exists():
                with self.snapshot():
                    return
            if any(Path(str(self.path) + suffix).exists() for suffix in ("-shm", "-wal", "-journal")):
                raise DietError("UNAVAILABLE")
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
            with closing(self._connect("rw")) as conn:
                if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise DietError("UNAVAILABLE")
                self._prepare(conn)
        except (OSError, sqlite3.Error):
            raise DietError("UNAVAILABLE") from None

    @contextmanager
    def _session(self, write):
        try:
            with closing(self._connect("rw" if write else "ro")) as conn:
                if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    raise DietError("UNAVAILABLE")
                if not write:
                    conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                self._verify(conn)
                yield Session(conn, self)
                conn.commit()
        except (sqlite3.Error, OSError):
            raise DietError("UNAVAILABLE") from None

    def snapshot(self):
        return self._session(False)

    def transaction(self):
        return self._session(True)

    def _file_state(self):
        info = self.path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _preview_copy(self, clone):
        wal = Path(str(self.path) + "-wal")
        shm = Path(str(self.path) + "-shm")
        for _ in range(3):
            if wal.exists() and shm.exists():
                # A live WAL database has shared locking available; SQLite pins a read snapshot.
                with closing(self._connect("ro")) as source:
                    source.execute("BEGIN")
                    self._verify(source)
                    source.backup(clone)
                    return
            before = self._file_state()
            if wal.exists() or shm.exists():
                continue
            # A checkpointed, closed WAL file would acquire sidecars if opened in normal ro mode.
            # Reject the immutable snapshot if the file or live WAL changed while copying.
            with closing(self._connect("ro", immutable=True)) as source:
                source.backup(clone)
            if not wal.exists() and not shm.exists() and before == self._file_state():
                self._verify(clone)
                return
        raise DietError("UNAVAILABLE")

    @contextmanager
    def preview(self):
        """Writable simulation only in memory; no migration against the original file."""
        self._check_path()
        try:
            with closing(sqlite3.connect(":memory:", isolation_level=None)) as clone:
                clone.row_factory = sqlite3.Row
                clone.execute("PRAGMA foreign_keys=ON")
                if self.path.exists():
                    self._preview_copy(clone)
                else:
                    self._prepare(clone)
                clone.execute("BEGIN")
                yield Session(clone, self)
        except (sqlite3.Error, OSError):
            raise DietError("UNAVAILABLE") from None

    def call(self, name, args):
        if len(encoded(args)) > MAX_BYTES:
            raise DietError("LIMIT")
        if name in READS:
            with self.snapshot() as session:
                return session.read(name, args)
        if name in WRITES:
            with self.transaction() as session:
                return session.write(name, args)
        raise DietError("NOT_FOUND")
