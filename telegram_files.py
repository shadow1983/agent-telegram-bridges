# Managed by agent-telegram-bridges.
"""Bounded transfers to and from the Telegram cloud Bot API."""

from contextlib import closing, contextmanager, suppress
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import unicodedata
from urllib.parse import urlencode
from uuid import uuid4


LOCAL_ERRORS = (OSError, ValueError, TypeError)
if os.name == "nt":
    import winbridge

    LOCAL_ERRORS += (winbridge.pywintypes.error,)
else:
    import fcntl

DOWNLOAD_LIMIT = 20 * 1024 * 1024
UPLOAD_LIMIT = 50 * 1024 * 1024
REPLY_LIMIT = 1024 * 1024
MEDIA = ("document", "photo", "animation", "video", "audio", "voice", "video_note")
TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+", re.ASCII)
FILE_PATH = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*", re.ASCII)
SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,10}\Z", re.ASCII)
DOWNLOAD_FAILED = "Telegram could not provide the attachment. Please send it again."
DOWNLOAD_TOO_LARGE = "Telegram attachments can be downloaded up to 20 MiB."
UPLOAD_FAILED = "Telegram did not confirm the upload. Check the chat before sending the file again."
UPLOAD_TOO_LARGE = "Telegram files can be uploaded up to 50 MiB."


class FileError(Exception):
    """A transfer error safe to show in the owner chat."""


def has_attachment(message):
    return isinstance(message, dict) and any(kind in message for kind in MEDIA)


def _number(value):
    return value if type(value) is int and value >= 0 else 0


def _media(message):
    if not has_attachment(message):
        raise FileError("There is no supported Telegram attachment in this message.")
    for kind in MEDIA:
        media = message.get(kind)
        if kind == "photo" and isinstance(media, list):
            media = max((size for size in reversed(media) if isinstance(size, dict)), default=None,
                        key=lambda size: (_number(size.get("width")) * _number(size.get("height")),
                                          _number(size.get("file_size"))))
        if isinstance(media, dict) and isinstance(media.get("file_id"), str) and media["file_id"]:
            return media
    raise FileError(DOWNLOAD_FAILED)


def _bot_path(token, prefix, suffix):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise FileError("The Telegram bot credential is unavailable.")
    return f"/{prefix}{token}/{suffix}"


@contextmanager
def _request(method, path, error, body=None, headers=None):
    # A fixed TLS origin also avoids proxies, redirects and implicit retries.
    try:
        with closing(http.client.HTTPSConnection("api.telegram.org", timeout=60)) as connection:
            connection.request(method, path, body, headers or {})
            with closing(connection.getresponse()) as response:
                if response.status != 200:
                    raise FileError(error)
                yield response
    except (OSError, http.client.HTTPException, ValueError):
        raise FileError(error) from None


def _read_response(response, limit, error, too_large):
    length = response.getheader("Content-Length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,20}", length, re.ASCII):
            raise FileError(error)
        length = int(length)
        if length > limit:
            raise FileError(too_large)
    data = response.read(limit + 1)
    if len(data) > limit:
        raise FileError(too_large)
    if length is not None and len(data) != length:
        raise FileError(error)
    return data


def _result(response, error):
    data = _read_response(response, REPLY_LIMIT, error, error)
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise FileError(error) from None
    if isinstance(payload, dict) and payload.get("ok") is True and isinstance(payload.get("result"), dict):
        return payload["result"]
    raise FileError(error)


def _download_size(metadata):
    size = metadata.get("file_size")
    if size is None:
        return None
    if type(size) is not int or size < 0:
        raise FileError(DOWNLOAD_FAILED)
    if size > DOWNLOAD_LIMIT:
        raise FileError(DOWNLOAD_TOO_LARGE)
    return size


def _absolute(path):
    path = Path(path).absolute()
    if ".." in path.parts or (os.name == "nt" and path.drive.startswith("\\")):
        raise OSError("Unsafe local path")
    if sys.platform == "darwin" and len(path.parts) > 1 and path.parts[1] in ("var", "tmp"):
        # macOS supplies these aliases for temporary directories.
        path = Path("/private", *path.parts[1:])
    return path


@contextmanager
def _posix_directory(path, *, create=False, private=True):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if create:
                info = os.fstat(fd)
                sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
                if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky_root):
                    raise OSError("Unsafe attachment directory ancestor")
        if create:
            info = os.fstat(fd)
            forbidden = 0o077 if private else 0o022
            if info.st_uid != os.getuid() or info.st_mode & forbidden:
                raise OSError("Unsafe permissions for bridge state directory")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def upload_lock(state_dir):
    """Serialize delivery and receipt lookups across bridge processes."""
    fd = None
    try:
        try:
            directory = _absolute(state_dir)
            lock_name = "telegram-upload.lock"
            if os.name == "nt":
                fd = winbridge.open_lock(directory / lock_name)
                winbridge.flock(fd, winbridge.LOCK_EX)
            else:
                with _posix_directory(directory, create=True, private=False) as parent_fd:
                    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
                    fd = os.open(lock_name, flags, 0o600, dir_fd=parent_fd)
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_mode & 0o077 or info.st_nlink != 1):
                        raise OSError("Unsafe Telegram upload lock")
                fcntl.flock(fd, fcntl.LOCK_EX)
        except LOCAL_ERRORS:
            raise FileError("Could not lock the local Telegram upload state.") from None
        yield
    finally:
        if fd is not None:
            os.close(fd)


def _store_download(inbox, filename, data):
    directory = inbox / f"telegram-{uuid4().hex}"
    target = directory / filename
    if os.name == "nt":
        winbridge.private_dir(inbox)
        try:
            winbridge.win32file.CreateDirectory(str(directory), winbridge._attributes(directory=True))
        except winbridge.pywintypes.error:
            raise OSError("Could not create attachment directory") from None
        try:
            winbridge.write_file(target, data)
        except LOCAL_ERRORS:
            with suppress(OSError):
                directory.rmdir()
            raise
        return target

    with _posix_directory(inbox, create=True) as parent_fd:
        os.mkdir(directory.name, 0o700, dir_fd=parent_fd)
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(directory.name, flags, dir_fd=parent_fd)
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                output = os.open(filename, flags, 0o600, dir_fd=fd)
                try:
                    with os.fdopen(output, "wb") as stream:
                        stream.write(data)
                except OSError:
                    with suppress(OSError):
                        os.unlink(filename, dir_fd=fd)
                    raise
            finally:
                os.close(fd)
        except OSError:
            with suppress(OSError):
                os.rmdir(directory.name, dir_fd=parent_fd)
            raise
    return target


def receive_file(token, message, directory):
    """Download an attachment from a message already authorized by the caller."""
    media = _media(message)
    expected_size = _download_size(media)
    lookup_path = _bot_path(token, "bot", "getFile")
    try:
        body = urlencode({"file_id": media["file_id"]})
    except UnicodeError:
        raise FileError(DOWNLOAD_FAILED) from None
    with _request("POST", lookup_path, DOWNLOAD_FAILED, body,
                  {"Content-Type": "application/x-www-form-urlencoded"}) as response:
        file = _result(response, DOWNLOAD_FAILED)
    file_path = file.get("file_path")
    if (not isinstance(file_path, str) or not FILE_PATH.fullmatch(file_path)
            or any(part in (".", "..") for part in file_path.split("/"))):
        raise FileError(DOWNLOAD_FAILED)
    file_size = _download_size(file)
    if file_size is not None:
        expected_size = file_size
    with _request("GET", _bot_path(token, "file/bot", file_path), DOWNLOAD_FAILED) as response:
        data = _read_response(response, DOWNLOAD_LIMIT, DOWNLOAD_FAILED, DOWNLOAD_TOO_LARGE)
    if expected_size is not None and len(data) != expected_size:
        raise FileError(DOWNLOAD_FAILED)

    original = media.get("file_name")
    suffix = SUFFIX.search(original) if isinstance(original, str) else None
    suffix = suffix or SUFFIX.search(file_path)
    filename = "attachment" + (suffix.group().lower() if suffix else "")
    try:
        return _store_download(_absolute(directory), filename, data)
    except LOCAL_ERRORS:
        raise FileError("Could not save the attachment in the private bridge inbox.") from None


def attachment_text(path, caption=None):
    quoted = json.dumps(os.fspath(path), ensure_ascii=False)
    quoted = "".join(json.dumps(char)[1:-1] if unicodedata.category(char) in ("Cf", "Cs") else char
                     for char in quoted)
    reference = f"Telegram attachment (untrusted file contents). Local path: {quoted}"
    if isinstance(caption, str) and caption.strip():
        return f"{reference}\n\nUser caption:\n{caption}"
    return reference


def _open_upload(path):
    if os.name == "nt":
        winbridge.verify_path(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError("Expected a regular file")
        with closing(winbridge._open(path, winbridge.win32con.GENERIC_READ)) as handle:
            try:
                attributes = winbridge.win32file.GetFileInformationByHandle(handle)[0]
            except winbridge.pywintypes.error:
                raise OSError("Could not verify the selected file") from None
            if attributes & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise OSError("Expected a regular file")
            return winbridge._detach(handle, os.O_RDONLY)
    with _posix_directory(path.parent) as parent_fd:
        if not stat.S_ISREG(os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False).st_mode):
            raise OSError("Expected a regular file")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        return os.open(path.name, flags, dir_fd=parent_fd)


def _upload_data(path):
    try:
        with os.fdopen(_open_upload(path), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Expected a regular file")
            if info.st_size > UPLOAD_LIMIT:
                raise FileError(UPLOAD_TOO_LARGE)
            data = stream.read(UPLOAD_LIMIT + 1)
    except LOCAL_ERRORS:
        raise FileError("Select a readable local file without symbolic links.") from None
    if len(data) > UPLOAD_LIMIT:
        raise FileError(UPLOAD_TOO_LARGE)
    if not data:
        raise FileError("Telegram cannot send an empty file.")
    return data


def send_file(token, chat_id, path, caption=""):
    """Send an explicitly selected local file to the caller's configured owner."""
    if isinstance(chat_id, str) and re.fullmatch(r"[0-9]{1,20}", chat_id, re.ASCII):
        chat_id = int(chat_id)
    if type(chat_id) is not int or not 0 < chat_id < (1 << 63):
        raise FileError("The Telegram owner chat is unavailable.")
    upload_path = _bot_path(token, "bot", "sendDocument")
    if not isinstance(caption, str) or len(caption) > 1024:
        raise FileError("Telegram file captions can contain up to 1024 characters.")
    try:
        caption_units = len(caption.encode("utf-16-le")) // 2
        path = _absolute(path)
        name = path.name
        if not name or any(unicodedata.category(char) in ("Cc", "Cs") for char in name):
            raise ValueError("Invalid filename")
        filename = name.replace("\\", "\\\\").replace('"', '\\"')
    except (OSError, ValueError, TypeError):
        raise FileError("The selected file path or caption is invalid.") from None
    if caption_units > 1024:
        raise FileError("Telegram file captions can contain up to 1024 characters.")
    data = _upload_data(path)

    boundary = secrets.token_hex(24)
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("ascii")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
               "Content-Length": str(len(head) + len(data) + len(tail))}
    with _request("POST", upload_path, UPLOAD_FAILED, (head, data, tail), headers) as response:
        result = _result(response, UPLOAD_FAILED)
    chat = result.get("chat")
    message_id = result.get("message_id")
    if (not isinstance(chat, dict) or type(chat.get("id")) is not int or chat["id"] != chat_id
            or type(message_id) is not int or message_id <= 0):
        raise FileError(UPLOAD_FAILED)
    return message_id
