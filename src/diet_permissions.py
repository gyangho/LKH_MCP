"""Filesystem trust checks for owner/operator-managed diet files."""
import os
from pathlib import Path
import stat


_LOCAL_SERVICE = "S-1-5-19"
_TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"


def _deny():
    raise PermissionError("Unsafe diet storage or configuration path")


def _windows_identity(service):
    import win32api
    import win32con
    import win32security as ws

    token = ws.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = ws.ConvertSidToStringSid(ws.GetTokenInformation(token, ws.TokenUser)[0])
    finally:
        token.Close()
    if not service and user == _LOCAL_SERVICE:
        _deny()
    trusted = {user, "S-1-5-18", "S-1-5-32-544"}
    if service:
        trusted.add(_LOCAL_SERVICE)
    return trusted


def _windows_acl(path, trusted, *, private, ancestor, directory):
    import win32security as ws

    descriptor = ws.GetFileSecurity(str(path), ws.OWNER_SECURITY_INFORMATION | ws.DACL_SECURITY_INFORMATION)
    owner = ws.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
    principals = trusted | ({_TRUSTED_INSTALLER} if ancestor else set())
    acl = descriptor.GetSecurityDescriptorDacl()
    if owner not in principals or acl is None:
        _deny()
    # OWNER RIGHTS always refers to the verified owner. On private directories
    # all effective child creation rights must already belong to trusted users.
    principals = principals | {"S-1-3-4"}
    inherit = ws.OBJECT_INHERIT_ACE | ws.CONTAINER_INHERIT_ACE
    secure_inheritance = False
    # Generic all/write, DELETE, WRITE_DAC/OWNER, write attributes/EA, delete child.
    replace_or_modify = 0x500D0150
    if not ancestor:
        replace_or_modify |= 0x6  # file write/append or directory add file/subdirectory
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        kind, flags = ace[0]
        if kind in (ws.ACCESS_DENIED_ACE_TYPE, ws.ACCESS_DENIED_OBJECT_ACE_TYPE):
            continue
        if kind != ws.ACCESS_ALLOWED_ACE_TYPE:
            _deny()
        principal = ws.ConvertSidToStringSid(ace[2])
        if principal in principals:
            secure_inheritance |= (flags & inherit) == inherit
            continue
        if flags & ws.INHERIT_ONLY_ACE:
            # Public ancestors grant template rights to future children. Each
            # existing component has its own effective ACL checked below.
            if not (private and directory and principal != "S-1-3-0"):
                continue
        if private or ace[1] & replace_or_modify:
            _deny()
    if private and directory and not secure_inheritance:
        _deny()


def protected_file(path, *, service=False, private=True, must_exist=True):
    """Validate the lexical file and every directory that could replace it.

    private=False permits public reads of pinned configuration/JWKS. service=True
    additionally trusts the repository's Windows LocalService account. must_exist
    is True for input, False for exclusive output, None for optional data files.
    """
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        _deny()
    try:
        trusted = _windows_identity(service) if os.name == "nt" else None
        for item in [*reversed(path.parents), path]:
            leaf = item == path
            ancestor = not leaf and item != path.parent
            try:
                info = item.lstat()
            except FileNotFoundError:
                if leaf and must_exist is not True:
                    break
                raise
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                _deny()
            if leaf:
                if must_exist is False or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    _deny()
            elif not stat.S_ISDIR(info.st_mode):
                _deny()
            confidential = private and not ancestor
            if os.name == "nt":
                _windows_acl(item, trusted, private=confidential, ancestor=ancestor, directory=not leaf)
            elif os.name == "posix":
                if info.st_uid not in {0, os.geteuid()}:
                    _deny()
                shared_sticky = ancestor and info.st_uid == 0 and info.st_mode & stat.S_ISVTX
                forbidden = 0o077 if confidential else 0o022
                if info.st_mode & forbidden and not shared_sticky:
                    _deny()
            else:
                _deny()
    except Exception:
        # pywin32 may raise pywintypes.error, which is not an OSError.
        raise PermissionError("Unsafe diet storage or configuration path") from None
    return path
