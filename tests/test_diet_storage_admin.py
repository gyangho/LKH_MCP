"""Real encrypted backups of synthetic SQLite records and unsuccessful restore paths."""
import base64
from contextlib import closing, nullcontext
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

from diet_records import DietError, DietStore
from diet_storage_admin import backup, initialize, restore
from tests.diet_test_permissions import private_temp




class DietStorageAdminTests(unittest.TestCase):
    def setUp(self):
        temporary = private_temp()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.key = self.directory / "operator.key"
        self.key.write_bytes(base64.b64encode(os.urandom(32)))
        self.key.chmod(0o600)
        self.store = DietStore(self.directory / "live.sqlite3", "synthetic-owner", b"s" * 32)
        self.archive = self.directory / "test.aes"
        self.target = self.directory / "restored.sqlite3"
        initialize(self.store)

    def activity(self, revision, steps):
        return self.store.call("diet_upsert_daily_activity", {
            "expected_revision": revision, "request_key": f"key-{revision}",
            "reason": "synthetic-revision", "data": {
                "day": "2026-12-07", "origin": "user", "source_label": "synthetic private label",
                "steps": steps}})

    def test_snapshot_with_uncheckpointed_wal_and_exact_restore(self):
        with closing(sqlite3.connect(self.store.path)) as pin:
            pin.execute("BEGIN")
            pin.execute("SELECT count(*) FROM record").fetchone()
            first = self.activity(0, 4)
            latest = self.activity(1, 7)
            self.assertGreater(Path(str(self.store.path) + "-wal").stat().st_size, 32)
            backup(self.store, self.archive, self.key)
            self.activity(2, 9)
        encrypted = self.archive.read_bytes()
        self.assertNotIn(b"SQLite format", encrypted)
        self.assertNotIn(b"synthetic private label", encrypted)
        restore(self.store, self.archive, self.target, self.key)
        restored = DietStore(self.target, self.store.owner, self.store.signing_key)
        with restored.snapshot() as read:
            self.assertEqual(read.version(), 2)
            row, = read.rows("activity")
            self.assertEqual((row["id"], row["data"]["steps"], row["revision"]),
                             (latest["id"], 7, 2))
        # The restored request receipts replay the same original metadata.
        self.store = restored
        self.assertEqual(self.activity(0, 4), first)

    def test_overwrite_sidecar_and_active_targets_refused(self):
        backup(self.store, self.archive, self.key)
        old = self.archive.read_bytes()
        with self.assertRaises(DietError):
            backup(self.store, self.archive, self.key)
        self.assertEqual(self.archive.read_bytes(), old)
        with self.assertRaises(DietError):
            initialize(self.store)
        with self.assertRaises(DietError):
            restore(self.store, self.archive, self.store.path, self.key)
        self.target.write_bytes(b"prior")
        with self.assertRaises(DietError):
            restore(self.store, self.archive, self.target, self.key)
        self.assertEqual(self.target.read_bytes(), b"prior")
        self.target.unlink()
        Path(str(self.target) + "-wal").write_bytes(b"companion")
        with self.assertRaises(DietError):
            restore(self.store, self.archive, self.target, self.key)
        self.assertFalse(self.target.exists())

    def test_wrong_key_wrong_owner_and_tamper_publish_nothing(self):
        backup(self.store, self.archive, self.key)
        other_key = self.directory / "other.key"
        other_key.write_bytes(base64.b64encode(os.urandom(32)))
        other_key.chmod(0o600)
        with self.assertRaises(InvalidTag):
            restore(self.store, self.archive, self.target, other_key)
        other = DietStore(self.store.path, "another-owner", b"x" * 32)
        with self.assertRaises(InvalidTag):
            restore(other, self.archive, self.target, self.key)
        corrupted = bytearray(self.archive.read_bytes())
        corrupted[-1] ^= 1
        self.archive.write_bytes(corrupted)
        with self.assertRaises(InvalidTag):
            restore(self.store, self.archive, self.target, self.key)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.directory.glob(".diet-stage-*")), [])

    def test_key_separation_and_incomplete_revision_history(self):
        self.key.write_bytes(base64.b64encode(self.store.signing_key))
        with self.assertRaises(DietError):
            backup(self.store, self.archive, self.key)
        self.key.write_bytes(base64.b64encode(os.urandom(32)))
        self.activity(0, 4)
        self.activity(1, 7)
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("DELETE FROM revision_history WHERE revision=1")
            db.commit()
        with self.assertRaises(DietError):
            backup(self.store, self.archive, self.key)
        self.assertFalse(self.archive.exists())

    def test_untrusted_acl_refused(self):
        injected = nullcontext()
        if os.name == "nt":
            import win32security as ws

            get = ws.GetFileSecurity
            descriptor = get(str(self.key), ws.DACL_SECURITY_INFORMATION | ws.OWNER_SECURITY_INFORMATION)
            acl = descriptor.GetSecurityDescriptorDacl()
            everyone = ws.ConvertStringSidToSid("S-1-1-0")
            acl.AddAccessAllowedAce(ws.ACL_REVISION, 0x120089, everyone)
            descriptor.SetSecurityDescriptorDacl(1, acl, 0)
            # Supply a real broad ACL descriptor even on ACL-virtualizing test hosts.
            injected = patch.object(ws, "GetFileSecurity", side_effect=lambda p, f:
                                    descriptor if Path(p) == self.key else get(p, f))
        else:
            self.key.chmod(0o644)
        with injected, self.assertRaises(DietError):
            backup(self.store, self.archive, self.key)
        self.assertFalse(self.archive.exists())
