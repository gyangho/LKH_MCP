"""Temporary test directory with operator-only ACLs, under a trusted parent."""
import os
from pathlib import Path
import tempfile


def private_temp():
    # Windows sandbox TEMP may grant package capabilities deletion rights above
    # the test folder. CI/agent checkouts can instead supply a trusted root.
    temporary = tempfile.TemporaryDirectory(dir=Path.cwd() if os.name == "nt" else None)
    if os.name == "nt":
        import win32api
        import win32con
        import win32security as ws

        token = ws.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            user = ws.GetTokenInformation(token, ws.TokenUser)[0]
        finally:
            token.Close()
        acl = ws.ACL()
        acl.AddAccessAllowedAceEx(ws.ACL_REVISION, ws.OBJECT_INHERIT_ACE | ws.CONTAINER_INHERIT_ACE,
                                  0x1F01FF, user)
        ws.SetNamedSecurityInfo(temporary.name, ws.SE_FILE_OBJECT,
                                ws.DACL_SECURITY_INFORMATION | ws.PROTECTED_DACL_SECURITY_INFORMATION,
                                None, None, acl, None)
    return temporary
