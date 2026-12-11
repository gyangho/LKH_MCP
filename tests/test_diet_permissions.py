"""Data secrecy and integrity of operator-provisioned diet paths."""
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from diet_permissions import protected_file
from tests.diet_test_permissions import private_temp


@contextmanager
def windows_grant(path, sid, mask):
    # Windows sandbox mounts can virtualize DACL writes. Exercise the policy
    # with the exact Win32 security descriptor while reading real ancestor ACLs.
    import win32security as ws

    get = ws.GetFileSecurity
    flags = ws.OWNER_SECURITY_INFORMATION | ws.DACL_SECURITY_INFORMATION
    descriptor = get(str(path), flags)
    acl = descriptor.GetSecurityDescriptorDacl()
    acl.AddAccessAllowedAce(ws.ACL_REVISION, mask, ws.ConvertStringSidToSid(sid))
    descriptor.SetSecurityDescriptorDacl(1, acl, 0)
    with patch.object(ws, "GetFileSecurity", side_effect=lambda p, f:
                      descriptor if Path(p) == path else get(p, f)):
        yield


class DietPermissionsTests(unittest.TestCase):
    def setUp(self):
        temp = private_temp()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.parent = self.root / "subtree"
        self.parent.mkdir(mode=0o700)
        self.path = self.parent / "jwks.json"
        self.path.write_text('{"keys":[]}', encoding="utf-8")
        self.path.chmod(0o600)

    def test_public_read_only_jwks_but_not_private_signing_key(self):
        ctx = nullcontext()
        if os.name == "nt":
            ctx = windows_grant(self.path, "S-1-1-0", 0x120089)  # file generic read
        else:
            self.path.chmod(0o644)
        with ctx:
            self.assertEqual(protected_file(self.path, private=False, service=True), self.path)
            with self.assertRaises(PermissionError):
                protected_file(self.path, service=True)

    def test_unsafe_jwks_file_and_replaceable_ancestor_are_refused(self):
        if os.name == "nt":
            ctx = windows_grant(self.path, "S-1-1-0", 0x2)
        else:
            self.path.chmod(0o666)
            ctx = nullcontext()
        with ctx, self.assertRaises(PermissionError):
            protected_file(self.path, private=False, service=True)
        if os.name == "nt":
            ctx = windows_grant(self.root, "S-1-1-0", 0x40)  # FILE_DELETE_CHILD
        else:
            self.path.chmod(0o644)
            self.root.chmod(0o777)
            ctx = nullcontext()
        with ctx, self.assertRaises(PermissionError):
            protected_file(self.path, private=False, service=True)

    @unittest.skipUnless(os.name == "nt", "Windows service identity")
    def test_service_data_and_operator_keys_have_distinct_trust(self):
        with windows_grant(self.path, "S-1-5-19", 0x120089):
            self.assertEqual(protected_file(self.path, service=True), self.path)
            with self.assertRaises(PermissionError):
                protected_file(self.path)
        with windows_grant(self.parent, "S-1-5-19", 0x1F01FF):
            self.assertEqual(protected_file(self.path, service=True), self.path)
            with self.assertRaises(PermissionError):
                protected_file(self.path)

    def test_no_parent_traversal_or_missing_or_occupied_target(self):
        self.assertEqual(protected_file(self.path), self.path)
        self.assertEqual(protected_file(self.parent / "absent", must_exist=None), self.parent / "absent")
        for path, exists in ((self.parent / ".." / "absent", None),
                             (self.parent / "absent", True), (self.path, False)):
            with self.assertRaises(PermissionError):
                protected_file(path, must_exist=exists)

    @unittest.skipUnless(os.name == "posix", "POSIX file aliases and modes")
    def test_rejects_symbolic_and_hard_links(self):
        symlink = self.root / "alias"
        symlink.symlink_to(self.parent, target_is_directory=True)
        with self.assertRaises(PermissionError):
            protected_file(symlink / self.path.name, private=False, service=True)
        hardlink = self.parent / "link.json"
        os.link(self.path, hardlink)
        with self.assertRaises(PermissionError):
            protected_file(self.path, private=False, service=True)
