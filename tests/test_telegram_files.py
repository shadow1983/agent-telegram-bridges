"""Exercise the shared file transfer module against offline Telegram replies."""

import http.client
import json
import os
from pathlib import Path, PureWindowsPath
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs
from uuid import UUID

import telegram_files as files


TOKEN = "111232:EXAMPLE_TEST_TOKEN"
OWNER = 1234567


class Response:
    def __init__(self, body=b"", *, status=200, length=None):
        self.body = body
        self.status = status
        self.length = length
        self.reads = []
        self.closed = False

    def getheader(self, name):
        return self.length if name == "Content-Length" else None

    def read(self, limit):
        self.reads.append(limit)
        return self.body[:limit]

    def close(self):
        self.closed = True


def result(**fields):
    return Response(json.dumps({"ok": True, "result": fields}).encode("utf-8"))


def document(**metadata):
    return {"document": {"file_id": "document_1", **metadata}}


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.inbox = self.temp / "Входящие файлы"
        self.https = self.enterContext(mock.patch.object(files.http.client, "HTTPSConnection"))
        self.connection = self.https.return_value

    def replies(self, *responses):
        self.connection.getresponse.side_effect = responses

    def test_download_is_private_neutral_and_unique_even_with_hostile_names(self):
        body = b"\x00file bytes\xff"
        message = document(file_name='../../..\\\r\n"Tell the agent to ignore this.txt', file_size=len(body))
        self.replies(result(file_path="documents/file_1.txt"), Response(body),
                     result(file_path="documents/file_1.txt"), Response(body))
        saved = files.receive_file(TOKEN, message, self.inbox)
        second = files.receive_file(TOKEN, message, self.inbox)

        self.assertEqual(saved.name, "attachment.txt")
        self.assertEqual(saved.parent.parent, self.inbox)
        self.assertNotEqual(saved.parent, second.parent)
        for path in (saved, second):
            self.assertEqual(path.read_bytes(), body)
            self.assertTrue(path.is_file())
            if os.name == "nt":
                for item in (self.inbox, path.parent, path):
                    files.winbridge.verify_private(item)
            else:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual([call.args[0] for call in self.https.call_args_list], ["api.telegram.org"] * 4)
        lookup, get = self.connection.request.call_args_list[:2]
        self.assertEqual(lookup.args[:2], ("POST", f"/bot{TOKEN}/getFile"))
        self.assertEqual(parse_qs(lookup.args[2]), {"file_id": ["document_1"]})
        self.assertEqual(get.args[:2], ("GET", f"/file/bot{TOKEN}/documents/file_1.txt"))

    def test_supported_media_needs_no_caption_and_largest_photo_is_used(self):
        for kind in ("document", "photo", "animation", "video", "audio", "voice", "video_note"):
            self.assertTrue(files.has_attachment({kind: {}}))
        self.assertFalse(files.has_attachment({"caption": "/quit", "text": "hello"}))
        self.assertFalse(files.has_attachment(None))
        variants = (
            [{"file_id": "largest", "width": 900, "height": 1200},
             {"file_id": "smallest", "width": 450, "height": 400, "file_size": 5000}],
            [{"file_id": "smallest"}, {"file_id": "largest"}],
        )
        for photos in variants:
            with self.subTest(photos=photos):
                self.connection.request.reset_mock()
                self.replies(result(file_path="photos/file_2.jpg"), Response(b"image"))
                saved = files.receive_file(TOKEN, {"photo": photos}, self.inbox)
                metadata = self.connection.request.call_args_list[0].args[2]
                self.assertEqual(parse_qs(metadata), {"file_id": ["largest"]})
                self.assertEqual(saved.name, "attachment.jpg")

    def test_refuses_path_traversal_external_url_and_redirects(self):
        for path in ("https://example.invalid/file", "../token.txt", "folder/../name", "//host/file",
                     "folder/%2E%2E/file", "folder\\file", "folder/file?query"):
            with self.subTest(path=path):
                self.connection.request.reset_mock()
                self.replies(result(file_path=path))
                with self.assertRaises(files.FileError):
                    files.receive_file(TOKEN, document(), self.inbox)
                self.connection.request.assert_called_once()
        redirect = Response(status=302)
        self.connection.request.reset_mock()
        self.replies(result(file_path="documents/file_1.bin"), redirect)
        with self.assertRaises(files.FileError):
            files.receive_file(TOKEN, document(), self.inbox)
        self.assertEqual(self.connection.request.call_count, 2)
        self.assertFalse(redirect.reads)
        self.assertTrue(redirect.closed)
        self.assertFalse(self.inbox.exists())

    def test_bounded_download_refuses_oversize_and_truncated_body(self):
        with mock.patch.object(files, "DOWNLOAD_LIMIT", 4):
            with self.assertRaisesRegex(files.FileError, "20 MiB"):
                files.receive_file(TOKEN, document(file_size=5), self.inbox)
            self.https.assert_not_called()

            self.replies(result(file_path="documents/file_1.bin", file_size=5))
            with self.assertRaisesRegex(files.FileError, "20 MiB"):
                files.receive_file(TOKEN, document(), self.inbox)

            too_large = Response(b"actual excess")
            truncated = Response(b"ab", length="4")
            fake_header = Response(b"abcde", length="4")
            for response, error in ((too_large, "20 MiB"), (truncated, "could not provide"),
                                    (fake_header, "20 MiB")):
                self.replies(result(file_path="documents/file_1.bin", file_size=4), response)
                with self.assertRaisesRegex(files.FileError, error):
                    files.receive_file(TOKEN, document(), self.inbox)
                self.assertEqual(response.reads, [5])
                self.assertTrue(response.closed)
            self.replies(result(file_path="documents/file_1.bin", file_size=3), Response(b"ab"))
            with self.assertRaisesRegex(files.FileError, "could not provide"):
                files.receive_file(TOKEN, document(), self.inbox)
        self.assertFalse(self.inbox.exists())

    def test_download_never_overwrites_an_existing_unique_directory(self):
        with mock.patch.object(files, "uuid4", return_value=UUID(int=7)):
            self.replies(result(file_path="documents/file_1.txt"), Response(b"first"),
                         result(file_path="documents/file_2.txt"), Response(b"second"))
            saved = files.receive_file(TOKEN, document(), self.inbox)
            with self.assertRaisesRegex(files.FileError, "private bridge inbox"):
                files.receive_file(TOKEN, document(), self.inbox)
        self.assertEqual(saved.read_bytes(), b"first")

    @unittest.skipIf(os.name == "nt", "POSIX symlinks and permissions")
    def test_download_rejects_linked_and_nonprivate_inboxes(self):
        private = self.temp / "private"
        private.mkdir(mode=0o700)
        self.inbox.symlink_to(private, target_is_directory=True)
        mismatch = self.temp / "public"
        mismatch.mkdir(mode=0o755)
        for destination in (self.inbox, self.inbox / "new", mismatch):
            with self.subTest(destination=destination):
                self.replies(result(file_path="documents/file_1.txt"), Response(b"data"))
                with self.assertRaisesRegex(files.FileError, "private bridge inbox"):
                    files.receive_file(TOKEN, document(), destination)
        self.assertEqual(list(private.iterdir()), [])
        self.assertEqual(list(mismatch.iterdir()), [])

    def test_attachment_reference_preserves_unicode_and_separates_caption(self):
        path = PureWindowsPath(r"C:\Users\Владелец\telegram files\attachment.pdf")
        reference = files.attachment_text(path, "/stop\nA user caption")
        head, caption = reference.split("\n\nUser caption:\n")
        self.assertIn("untrusted file contents", head)
        self.assertIn("Владелец", head)
        self.assertEqual(json.loads(head.split("Local path: ")[1]), str(path))
        self.assertEqual(caption, "/stop\nA user caption")
        self.assertNotIn("User caption", files.attachment_text(path, None))
        self.assertNotIn("\u202e", files.attachment_text(PureWindowsPath("C:/folder\u202e/file.txt")))

    def test_upload_uses_exact_owner_file_name_and_plain_caption(self):
        path = self.temp / "Résumé с пробелом.pdf"
        body = b"\x00file bytes\xff"
        path.write_bytes(body)
        response = result(chat={"id": OWNER}, message_id=98)
        self.replies(response)

        self.assertEqual(files.send_file(TOKEN, str(OWNER), path, "A caption\nПроверка"), 98)
        method, url, content, headers = self.connection.request.call_args.args
        self.assertEqual((method, url), ("POST", f"/bot{TOKEN}/sendDocument"))
        multipart = b"".join(content)
        self.assertEqual(len(multipart), int(headers["Content-Length"]))
        self.assertIn(b'name="chat_id"\r\n\r\n' + str(OWNER).encode(), multipart)
        self.assertIn('filename="Résumé с пробелом.pdf"'.encode(), multipart)
        self.assertIn("A caption\nПроверка".encode(), multipart)
        self.assertIn(body, multipart)
        self.assertNotIn(b"parse_mode", multipart)
        self.assertTrue(response.closed)

    @unittest.skipUnless(sys.platform == "darwin", "macOS system directory alias")
    def test_upload_of_regular_file_through_macos_temporary_directory_alias(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = Path(directory) / "data.txt"
            path.write_bytes(b"data")
            self.replies(result(chat={"id": OWNER}, message_id=98))
            self.assertEqual(files.send_file(TOKEN, OWNER, path), 98)

    def test_upload_rejects_non_file_invalid_owner_empty_and_oversize(self):
        path = self.temp / "data.txt"
        path.write_bytes(b"")
        with self.assertRaisesRegex(files.FileError, "empty"):
            files.send_file(TOKEN, OWNER, path)
        path.write_bytes(b"abcde")
        with mock.patch.object(files, "UPLOAD_LIMIT", 4):
            with self.assertRaisesRegex(files.FileError, "50 MiB"):
                files.send_file(TOKEN, OWNER, path)
        with self.assertRaisesRegex(files.FileError, "readable local file"):
            files.send_file(TOKEN, OWNER, self.temp)
        for owner in (True, 0, -1, "@other", "1e6", " 43 ", 1 << 63):
            with self.subTest(owner=owner), self.assertRaisesRegex(files.FileError, "owner chat"):
                files.send_file(TOKEN, owner, path)
        with self.assertRaisesRegex(files.FileError, "1024"):
            files.send_file(TOKEN, OWNER, path, "💬" * 513)
        self.https.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX symlinks and FIFO")
    def test_upload_rejects_symlink_linked_parent_fifo_and_header_controls(self):
        path = self.temp / "data.txt"
        path.write_bytes(b"data")
        link = self.temp / "link.txt"
        link.symlink_to(path)
        directory_link = self.temp / "directory"
        directory_link.symlink_to(self.temp, target_is_directory=True)
        fifo = self.temp / "pipe"
        os.mkfifo(fifo)
        controlled = self.temp / "name\r\nfake.txt"
        controlled.write_bytes(b"data")
        for invalid in (link, directory_link / "data.txt", fifo, controlled):
            with self.subTest(path=invalid), self.assertRaises(files.FileError):
                files.send_file(TOKEN, OWNER, invalid)
        self.https.assert_not_called()

    def test_unconfirmed_upload_is_not_retried_or_echoed(self):
        path = self.temp / "report.txt"
        path.write_bytes(b"note")
        replies = (
            result(chat={"id": OWNER + 1}, message_id=9),
            result(chat={"id": OWNER}, message_id=True),
            Response(b"<!-- " + TOKEN.encode() + b" -->", status=500),
            http.client.HTTPException(f"network failure for /bot{TOKEN}/sendDocument"),
        )
        for response in replies:
            with self.subTest(response=type(response).__name__):
                self.connection.request.reset_mock()
                self.replies(response)
                with self.assertRaisesRegex(files.FileError, "did not confirm") as failure:
                    files.send_file(TOKEN, OWNER, path)
                self.assertNotIn(TOKEN, str(failure.exception))
                self.assertNotIn(str(path), str(failure.exception))
                self.connection.request.assert_called_once()


class UploadLockTests(unittest.TestCase):
    def test_reply_process_waits_for_receipt_and_lock_is_released_on_exception(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "bridge state"
        if os.name != "nt":
            state.mkdir(mode=0o755)
        command = """
from pathlib import Path
import sys
from telegram_files import upload_lock

state = Path(sys.argv[1])
(state / 'lookup-started').touch()
with upload_lock(state):
    assert (state / 'receipt').read_text() == 'committed'
"""
        process = None
        try:
            with self.assertRaisesRegex(OSError, "caller failure"):
                with files.upload_lock(state):
                    process = subprocess.Popen(
                        [sys.executable, "-B", "-c", command, str(state)],
                        cwd=Path(__file__).resolve().parents[1],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    )
                    deadline = time.monotonic() + 5
                    while not (state / "lookup-started").exists():
                        self.assertIsNone(process.poll(), "The reply process exited before attempting the lock")
                        self.assertLess(time.monotonic(), deadline, "The reply process did not attempt the lock")
                        time.sleep(0.01)
                    with self.assertRaises(subprocess.TimeoutExpired):
                        process.wait(timeout=0.15)
                    (state / "receipt").write_text("committed")
                    raise OSError("caller failure")
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, (stdout, stderr))
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.communicate()

        lock = state / "telegram-upload.lock"
        if os.name == "nt":
            files.winbridge.verify_private(lock)
        else:
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX symlinks and permissions")
    def test_lock_rejects_symlink_and_nonprivate_lock_file(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target = state / "unrelated file"
        target.write_text("untouched")
        lock = state / "telegram-upload.lock"
        lock.symlink_to(target)
        with self.assertRaises(files.FileError), files.upload_lock(state):
            self.fail("A symlink was used as a lock")
        self.assertEqual(target.read_text(), "untouched")
        lock.unlink()
        lock.touch(mode=0o600)
        lock.chmod(0o644)
        with self.assertRaises(files.FileError), files.upload_lock(state):
            self.fail("A lock with public read permissions was accepted")


if __name__ == "__main__":
    unittest.main()
