"""Offline operator commands for the dedicated personal diet database."""

import argparse
import base64
from contextlib import closing
import hmac
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from diet_config import DietConfig
from diet_permissions import protected_file
from diet_records import DietError, DietStore

MAGIC = b"LKHDIET\x01"
MAX_DB_BYTES = 256 * 1024 * 1024
COUNTS = struct.Struct(">QQQ")
OVERHEAD = len(MAGIC) + 12 + 16 + COUNTS.size


def _reject():
    raise DietError("UNAVAILABLE")


def _private_path(path, *, must_exist, service=False):
    try:
        return protected_file(path, service=service, must_exist=must_exist)
    except OSError:
        raise DietError("UNAVAILABLE") from None


def _read(path, limit):
    with _private_path(path, must_exist=True).open("rb") as fp:
        data = fp.read(limit + 1)
    if len(data) > limit:
        raise DietError("LIMIT")
    return data


def _key(store, key_file):
    raw = base64.b64decode(_read(key_file, 128).strip(), validate=True)
    if len(raw) != 32 or hmac.compare_digest(raw, store.signing_key):
        _reject()
    return raw


def _manifest(db, owner):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        _reject()
    if db.execute("SELECT version FROM schema_version").fetchall() != [(1,)]:
        _reject()
    if db.execute("SELECT id,binding_ref FROM owner").fetchall() != [(owner, owner)]:
        _reject()
    # A valid revision chain is contiguous from one and the latest payload is current.
    invalid = db.execute("""
        SELECT 1 FROM record AS r
        LEFT JOIN revision_history AS h ON (h.owner_id,h.record_id)=(r.owner_id,r.id)
        GROUP BY r.owner_id,r.id
        HAVING min(h.revision) IS NOT 1 OR count(h.revision)<>r.revision
            OR max(h.revision)<>r.revision
            OR max(CASE WHEN h.revision=r.revision THEN h.after_payload END) IS NOT r.payload
        LIMIT 1""").fetchone()
    if invalid:
        _reject()
    return COUNTS.pack(db.execute("SELECT count(*) FROM record").fetchone()[0],
                       db.execute("SELECT count(*) FROM revision_history").fetchone()[0],
                       db.execute("SELECT count(*) FROM request_receipt").fetchone()[0])


def _destination(path, *, service=False):
    path = _private_path(path, must_exist=False, service=service)
    if path.name.lower().endswith(("-wal", "-shm", "-journal")):
        _reject()
    return path


def _sidecars(path):
    return [Path(str(path) + ext) for ext in ("-wal", "-shm", "-journal")]


def _no_sidecars(path):
    if any(os.path.lexists(p) for p in _sidecars(path)):
        _reject()


def _publish(path, data, verify=None):
    # A same-directory hard link makes publication atomic and refuses an existing name.
    fd, temp_name = tempfile.mkstemp(prefix=".diet-stage-", dir=path.parent)
    staging = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            _private_path(staging, must_exist=True, service=verify is not None)
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        if verify:
            verify(staging)
            _no_sidecars(path)
        if os.name == "nt":
            # Win32 MoveFile without REPLACE_EXISTING rejects an occupied target.
            os.rename(staging, path)
        else:
            os.link(staging, path)
    finally:
        for temp in [*_sidecars(staging), staging]:
            temp.unlink(missing_ok=True)


def initialize(store):
    _destination(store.path, service=True)
    _no_sidecars(store.path)
    store.initialize()
    _private_path(store.path, must_exist=True, service=True)


def backup(store, archive, key_file):
    _private_path(store.path, must_exist=True, service=True)
    for companion in _sidecars(store.path):
        _private_path(companion, must_exist=None, service=True)
    archive = _destination(archive)
    key = _key(store, key_file)
    with closing(sqlite3.connect(":memory:")) as copy, store.snapshot() as source:
        source.backup_to(copy, max_bytes=MAX_DB_BYTES)
        counts = _manifest(copy, store.owner)
        image = copy.serialize()
    if len(image) > MAX_DB_BYTES:
        raise DietError("LIMIT")
    nonce = os.urandom(12)
    aad = MAGIC + store.owner.encode("utf-8")
    encrypted = AESGCM(key).encrypt(nonce, counts + image, aad)
    _publish(archive, MAGIC + nonce + encrypted)


def restore(store, archive, target, key_file):
    target = _destination(target, service=True)
    if target == store.path:
        _reject()
    _no_sidecars(target)
    # Also enforces isolation from management DB and companion paths.
    DietStore(target, store.owner, store.signing_key)
    key = _key(store, key_file)
    blob = _read(archive, MAX_DB_BYTES + OVERHEAD)
    if not blob.startswith(MAGIC) or len(blob) <= OVERHEAD:
        _reject()
    start = len(MAGIC)
    aad = MAGIC + store.owner.encode("utf-8")
    plaintext = AESGCM(key).decrypt(blob[start:start+12], blob[start+12:], aad)
    counts, image = plaintext[:COUNTS.size], plaintext[COUNTS.size:]

    def verify(staging):
        with closing(sqlite3.connect(staging.as_uri() + "?mode=rw", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            # The copied image has no external WAL. Restore WAL mode for DietStore.
            if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                _reject()
            if _manifest(db, store.owner) != counts:
                _reject()
        _no_sidecars(staging)

    _publish(target, image, verify)


def main():
    parser = argparse.ArgumentParser(description="Isolated diet database maintenance")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    for name in ("backup", "restore"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--archive", type=Path, required=True)
        cmd.add_argument("--key-file", type=Path, required=True)
        if name == "restore":
            cmd.add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    try:
        store = DietConfig.from_env().store()
        if args.command == "init":
            initialize(store)
        elif args.command == "backup":
            backup(store, args.archive, args.key_file)
        else:
            restore(store, args.archive, args.target, args.key_file)
    except (DietError, OSError, ValueError, InvalidTag, sqlite3.Error):
        print("Diet storage operation failed.", file=sys.stderr)
        return 1
    print("Diet storage operation completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
