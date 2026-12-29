"""Native Windows primitives shared by setup and the bridge processes."""

import errno
from contextlib import closing
from functools import lru_cache
import msvcrt
import ntsecuritycon
import os
from pathlib import Path
import re
import stat
import sys
from uuid import uuid4

import pywintypes
import win32api
import win32con
import win32crypt
import win32event
import win32file
import win32process
import win32security


LOCK_EX = 2
LOCK_NB = 4
LOCK_UN = 8
SECURITY_INFO = win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION
SHARE_ALL = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE
NO_FOLLOW = win32file.FILE_FLAG_OPEN_REPARSE_POINT | win32con.FILE_FLAG_BACKUP_SEMANTICS
TOKEN_PATTERN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+", re.ASCII)
TRUSTED_SYSTEM_SIDS = {"S-1-5-18", "S-1-5-32-544"}  # SYSTEM and local Administrators
UNTRUSTED_WRITE_MASK = (0x10000000 | 0x40000000 | win32con.DELETE | win32con.WRITE_DAC |
                        win32con.WRITE_OWNER | 0x156)
UI_FORBIDDEN = 1  # CRYPTPROTECT_UI_FORBIDDEN, without CRYPTPROTECT_LOCAL_MACHINE


@lru_cache(maxsize=1)
def user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    with closing(token):
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    return win32security.ConvertSidToStringSid(sid)


def security_sddl(*, directory=False):
    sid = user_sid()
    inheritance = "OICI" if directory else ""
    return f"O:{sid}D:P" + "".join(f"(A;{inheritance};FA;;;{owner})" for owner in (sid, "SY", "BA"))


def verify_security(descriptor, *, private=True, require_user_owner=False):
    """Reject unsafe owners and access grants, leaving existing ACLs untouched."""
    trusted = TRUSTED_SYSTEM_SIDS | {user_sid()}
    owners = {user_sid()} if require_user_owner else trusted
    owner = descriptor.GetSecurityDescriptorOwner()
    dacl = descriptor.GetSecurityDescriptorDacl()
    if owner is None or win32security.ConvertSidToStringSid(owner) not in owners or dacl is None:
        raise OSError("Windows path or task has unsafe ownership or permissions.")
    for index in range(dacl.GetAceCount()):
        (ace_type, _), mask, *fields = dacl.GetAce(index)
        if ace_type == win32security.ACCESS_DENIED_ACE_TYPE:
            continue
        if (ace_type != win32security.ACCESS_ALLOWED_ACE_TYPE or
                (win32security.ConvertSidToStringSid(fields[-1]) not in trusted and
                 (private or mask & UNTRUSTED_WRITE_MASK))):
            raise OSError("Windows path or task has unsafe ownership or permissions.")


def _attributes(*, directory=False):
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        security_sddl(directory=directory), win32security.SDDL_REVISION_1)
    return attributes


def verify_path(path):
    """Check existing components without following reparse points or requiring existence."""
    target = Path(path).absolute()
    if ".." in target.parts or any(":" in part for part in target.parts[1:]):
        raise OSError("An unsafe Windows path was specified.")
    for item in (*reversed(target.parents), target):
        try:
            flags = item.lstat().st_file_attributes
        except FileNotFoundError:
            return
        if flags & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Bridge paths must not contain Windows reparse points.")
        if item != target and not flags & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise OSError("A bridge path component is not a directory.")


def _open(path, access, *, create=win32con.OPEN_EXISTING, attributes=None):
    verify_path(path)
    try:
        return win32file.CreateFile(str(path), access, SHARE_ALL, attributes, create, NO_FOLLOW, None)
    except pywintypes.error as error:
        if error.winerror in (2, 3):
            raise FileNotFoundError("A Windows bridge file is missing.") from None
        if error.winerror in (80, 183):
            raise FileExistsError("A Windows bridge file already exists.") from None
        raise OSError("A Windows bridge path could not be opened.") from None


def _verify_handle(handle, *, private, directory=None):
    try:
        info = win32file.GetFileInformationByHandle(handle)
        flags = info[0]
        is_dir = bool(flags & stat.FILE_ATTRIBUTE_DIRECTORY)
        if (flags & stat.FILE_ATTRIBUTE_REPARSE_POINT or (directory is not None and is_dir != directory) or
                (not is_dir and info[7] != 1)):
            raise OSError("A Windows bridge path has an unexpected type or link.")
        descriptor = win32security.GetSecurityInfo(handle, win32security.SE_FILE_OBJECT, SECURITY_INFO)
        verify_security(descriptor, private=private)
    except pywintypes.error:
        raise OSError("Windows bridge ownership or permissions could not be verified.") from None


def _handle(fd_or_file):
    fd = fd_or_file if isinstance(fd_or_file, int) else fd_or_file.fileno()
    return msvcrt.get_osfhandle(fd)


def verify_private(path_or_fd):
    if isinstance(path_or_fd, int) or hasattr(path_or_fd, "fileno"):
        _verify_handle(_handle(path_or_fd), private=True)
    else:
        verify_owned(path_or_fd, private=True)


def verify_owned(path, *, private=False, directory=None):
    with closing(_open(path, win32con.READ_CONTROL | ntsecuritycon.FILE_READ_ATTRIBUTES)) as handle:
        _verify_handle(handle, private=private, directory=directory)


def private_dir(path):
    """Create a private, inheritable ACL at creation time and verify existing directories."""
    path = Path(path).absolute()
    verify_path(path)
    if not path.exists():
        if path.parent == path:
            raise OSError("The Windows drive for a bridge path is unavailable.")
        if not path.parent.is_dir():
            private_dir(path.parent)
        try:
            win32file.CreateDirectory(str(path), _attributes(directory=True))
        except pywintypes.error as error:
            if error.winerror != 183:
                raise OSError("A private Windows bridge directory could not be created.") from None
    verify_owned(path, private=True, directory=True)
    return path


def _detach(handle, flags):
    native = handle.Detach()
    try:
        return msvcrt.open_osfhandle(native, flags | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        win32api.CloseHandle(native)
        raise


def open_lock(path):
    private_dir(path.parent)
    with closing(_open(path, win32con.GENERIC_READ | win32con.GENERIC_WRITE, create=win32con.OPEN_ALWAYS,
                       attributes=_attributes())) as handle:
        _verify_handle(handle, private=True, directory=False)
        return _detach(handle, os.O_RDWR)


def flock(fd_or_file, operation):
    handle = _handle(fd_or_file)
    overlap = pywintypes.OVERLAPPED()
    try:
        if operation == LOCK_UN:
            win32file.UnlockFileEx(handle, 1, 0, overlap)
        elif operation in (LOCK_EX, LOCK_EX | LOCK_NB):
            flags = 2 | bool(operation & LOCK_NB)  # LOCKFILE_EXCLUSIVE_LOCK and FAIL_IMMEDIATELY
            win32file.LockFileEx(handle, flags, 1, 0, overlap)
        else:
            raise ValueError("Unsupported Windows bridge lock operation.")
    except pywintypes.error as error:
        if error.winerror == 33 and operation & LOCK_NB:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError(errno.EAGAIN, "The bridge lock is already held.") from None
        raise OSError("A Windows bridge file lock operation failed.") from None


def read_file(path, *, private=True):
    with closing(_open(path, win32con.GENERIC_READ)) as handle:
        _verify_handle(handle, private=private, directory=False)
        with os.fdopen(_detach(handle, os.O_RDONLY), "rb") as stream:
            return stream.read()


def write_file(path, data, *, previous=None, private_parent=True):
    path = Path(path)
    if private_parent or not path.parent.exists():
        private_dir(path.parent)
    else:
        verify_owned(path.parent, directory=True)
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    with closing(_open(temp, win32con.GENERIC_WRITE, create=win32con.CREATE_NEW,
                       attributes=_attributes())) as handle:
        try:
            with os.fdopen(_detach(handle, os.O_WRONLY), "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                current = read_file(path, private=private_parent)
            except FileNotFoundError:
                current = None
            if current != previous:
                raise OSError("A setup file changed during this operation.")
            if previous is None:
                os.rename(temp, path)  # Windows refuses an existing destination.
            else:
                os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def token_path(agent, home=None):
    if agent not in ("codex", "claude", "antigravity"):
        raise ValueError("Unknown Telegram bridge.")
    return (Path.home() if home is None else Path(home)) / ".config/agent-telegram-bridges" / f"{agent}.dpapi"


def _entropy(agent):
    return f"agent-telegram-bridges/{agent}".encode("ascii")


def save_token(agent, token, home=None):
    path = token_path(agent, home)
    if not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("Invalid bot token format.")
    try:
        data = win32crypt.CryptProtectData(token.encode("ascii"), None, _entropy(agent), None, None, UI_FORBIDDEN)
    except pywintypes.error:
        raise OSError("Windows could not protect the bot token.") from None
    write_file(path, data)


def read_token(agent, home=None):
    path = token_path(agent, home)
    verify_owned(path.parent, private=True, directory=True)
    try:
        _, plaintext = win32crypt.CryptUnprotectData(read_file(path), _entropy(agent), None, None, UI_FORBIDDEN)
        token = plaintext.decode("ascii")
    except (pywintypes.error, UnicodeError):
        raise OSError("Windows could not read the paired bot token.") from None
    if not TOKEN_PATTERN.fullmatch(token):
        raise OSError("The paired bot token has an invalid format.")
    return token


def _process(pid, *, start=False):
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        return None
    try:
        # SYNCHRONIZE and PROCESS_QUERY_LIMITED_INFORMATION do not grant termination rights.
        with closing(win32api.OpenProcess(win32con.SYNCHRONIZE | 0x1000, False, pid)) as handle:
            if win32event.WaitForSingleObject(handle, 0) != win32con.WAIT_TIMEOUT:
                return None
            return win32process.GetProcessTimes(handle)["CreationTime"].isoformat() if start else True
    except pywintypes.error:
        return None


def process_alive(pid):
    return _process(pid) is True


def process_start(pid):
    return _process(pid, start=True)


def ensure_stdio():
    """Supply streams for Task Scheduler runs using pythonw.exe."""
    for name, mode in (("stdin", "r"), ("stdout", "w"), ("stderr", "w")):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, mode, encoding="utf-8"))
