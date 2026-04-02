"""
test_ftp_swift.py
─────────────────────────────────────────────────────────────────────────────
Unit tests for the FTP-Swift gateway.

Uses unittest.mock to stub out Swift API calls so the tests run without a
live Swift cluster. Each test validates the translation logic between an FTP
operation and the Swift API call it should trigger.

Run:
    pip install pytest
    pytest test_ftp_swift.py -v
"""

import io
import unittest
from unittest.mock import MagicMock, patch, call

from ftp_swift_server import SwiftClient, SwiftFS


# ─── SwiftClient Tests ────────────────────────────────────────────────────────

class TestSwiftClient(unittest.TestCase):

    def setUp(self):
        self.client = SwiftClient(
            auth_url="http://swift.example.com/auth/v1.0",
            user="testuser",
            key="testpass",
        )
        # Stub the underlying connection
        self.mock_conn = MagicMock()
        self.client._conn = self.mock_conn

    def test_list_containers(self):
        self.mock_conn.get_account.return_value = (
            {},
            [{"name": "photos"}, {"name": "backups"}]
        )
        result = self.client.list_containers()
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["name"], "photos")
        self.mock_conn.get_account.assert_called_once()

    def test_list_objects(self):
        self.mock_conn.get_container.return_value = (
            {},
            [
                {"name": "images/cat.jpg", "bytes": 1024},
                {"subdir": "images/"},
            ]
        )
        result = self.client.list_objects("photos", prefix="images/")
        self.assertEqual(len(result), 2)
        self.mock_conn.get_container.assert_called_once_with(
            "photos", prefix="images/", delimiter="/"
        )

    def test_get_object_success(self):
        self.mock_conn.get_object.return_value = ({}, b"file content here")
        result = self.client.get_object("photos", "cat.jpg")
        self.assertEqual(result, b"file content here")

    def test_get_object_failure_returns_none(self):
        import swiftclient
        self.mock_conn.get_object.side_effect = swiftclient.ClientException("404")
        result = self.client.get_object("photos", "missing.jpg")
        self.assertIsNone(result)

    def test_put_object(self):
        self.mock_conn.put_object.return_value = None
        result = self.client.put_object("photos", "new.jpg", b"image data")
        self.assertTrue(result)
        self.mock_conn.put_object.assert_called_once_with(
            "photos", "new.jpg",
            contents=b"image data",
            content_type="application/octet-stream",
        )

    def test_delete_object(self):
        result = self.client.delete_object("photos", "old.jpg")
        self.assertTrue(result)
        self.mock_conn.delete_object.assert_called_once_with("photos", "old.jpg")

    def test_head_object(self):
        self.mock_conn.head_object.return_value = {
            "content-length": "2048",
            "content-type": "image/jpeg",
        }
        headers = self.client.head_object("photos", "cat.jpg")
        self.assertEqual(headers["content-length"], "2048")

    def test_create_container(self):
        result = self.client.create_container("new-bucket")
        self.assertTrue(result)
        self.mock_conn.put_container.assert_called_once_with("new-bucket")

    def test_delete_container(self):
        result = self.client.delete_container("old-bucket")
        self.assertTrue(result)
        self.mock_conn.delete_container.assert_called_once_with("old-bucket")

    def test_copy_object(self):
        result = self.client.copy_object("src-bucket", "file.txt",
                                         "dst-bucket", "renamed.txt")
        self.assertTrue(result)
        self.mock_conn.copy_object.assert_called_once_with(
            "src-bucket", "file.txt",
            destination="/dst-bucket/renamed.txt"
        )


# ─── SwiftFS Path Parsing Tests ───────────────────────────────────────────────

class TestSwiftFSPathParsing(unittest.TestCase):
    """
    _parse_path is the core translation function.
    Validate it handles every FTP path shape correctly.
    """

    def setUp(self):
        SwiftFS.swift = MagicMock()
        self.fs = SwiftFS.__new__(SwiftFS)

    def test_root_path(self):
        container, obj = self.fs._parse_path("/")
        self.assertIsNone(container)
        self.assertEqual(obj, "")

    def test_container_only(self):
        container, obj = self.fs._parse_path("/mybucket")
        self.assertEqual(container, "mybucket")
        self.assertEqual(obj, "")

    def test_container_with_trailing_slash(self):
        container, obj = self.fs._parse_path("/mybucket/")
        self.assertEqual(container, "mybucket")
        self.assertEqual(obj, "")

    def test_container_with_object(self):
        container, obj = self.fs._parse_path("/mybucket/file.txt")
        self.assertEqual(container, "mybucket")
        self.assertEqual(obj, "file.txt")

    def test_nested_object_path(self):
        container, obj = self.fs._parse_path("/mybucket/a/b/c/file.txt")
        self.assertEqual(container, "mybucket")
        self.assertEqual(obj, "a/b/c/file.txt")

    def test_empty_path(self):
        container, obj = self.fs._parse_path("")
        self.assertIsNone(container)
        self.assertEqual(obj, "")


# ─── SwiftFS Operation Tests ──────────────────────────────────────────────────

class TestSwiftFSOperations(unittest.TestCase):

    def setUp(self):
        SwiftFS.swift = MagicMock()
        self.fs = SwiftFS.__new__(SwiftFS)

    def test_listdir_root_returns_container_names(self):
        SwiftFS.swift.list_containers.return_value = [
            {"name": "photos"}, {"name": "backups"}
        ]
        result = self.fs.listdir("/")
        self.assertEqual(result, ["photos", "backups"])

    def test_listdir_container_returns_object_names(self):
        SwiftFS.swift.list_objects.return_value = [
            {"name": "cat.jpg", "bytes": 1024},
            {"name": "dog.jpg", "bytes": 2048},
        ]
        result = self.fs.listdir("/photos")
        self.assertIn("cat.jpg", result)
        self.assertIn("dog.jpg", result)

    def test_isfile_existing_object(self):
        SwiftFS.swift.head_object.return_value = {"content-length": "100"}
        self.assertTrue(self.fs.isfile("/photos/cat.jpg"))

    def test_isfile_missing_object(self):
        SwiftFS.swift.head_object.return_value = None
        self.assertFalse(self.fs.isfile("/photos/missing.jpg"))

    def test_isfile_root_is_not_file(self):
        self.assertFalse(self.fs.isfile("/"))

    def test_isdir_root(self):
        self.assertTrue(self.fs.isdir("/"))

    def test_isdir_existing_container(self):
        SwiftFS.swift.list_containers.return_value = [{"name": "photos"}]
        self.assertTrue(self.fs.isdir("/photos"))

    def test_isdir_nonexistent_container(self):
        SwiftFS.swift.list_containers.return_value = [{"name": "backups"}]
        self.assertFalse(self.fs.isdir("/photos"))

    def test_open_existing_object(self):
        SwiftFS.swift.get_object.return_value = b"hello world"
        result = self.fs.open("/photos/hello.txt", "rb")
        self.assertEqual(result.read(), b"hello world")

    def test_open_missing_object_raises(self):
        SwiftFS.swift.get_object.return_value = None
        with self.assertRaises(FileNotFoundError):
            self.fs.open("/photos/missing.txt", "rb")

    def test_remove_calls_delete(self):
        self.fs.remove("/photos/old.jpg")
        SwiftFS.swift.delete_object.assert_called_once_with("photos", "old.jpg")

    def test_remove_root_raises(self):
        with self.assertRaises(PermissionError):
            self.fs.remove("/")

    def test_mkdir_creates_container(self):
        self.fs.mkdir("/new-bucket")
        SwiftFS.swift.create_container.assert_called_once_with("new-bucket")

    def test_mkdir_prefix_is_noop(self):
        # Creating a pseudo-directory inside a container is a no-op in Swift
        self.fs.mkdir("/photos/subfolder")
        SwiftFS.swift.create_container.assert_not_called()

    def test_rmdir_deletes_container(self):
        self.fs.rmdir("/old-bucket")
        SwiftFS.swift.delete_container.assert_called_once_with("old-bucket")

    def test_rename_copies_then_deletes(self):
        SwiftFS.swift.copy_object.return_value = True
        self.fs.rename("/photos/old.jpg", "/photos/new.jpg")
        SwiftFS.swift.copy_object.assert_called_once_with(
            "photos", "old.jpg", "photos", "new.jpg"
        )
        SwiftFS.swift.delete_object.assert_called_once_with("photos", "old.jpg")

    def test_getsize(self):
        SwiftFS.swift.head_object.return_value = {"content-length": "4096"}
        size = self.fs.getsize("/photos/large.jpg")
        self.assertEqual(size, 4096)

    def test_getsize_missing_returns_zero(self):
        SwiftFS.swift.head_object.return_value = None
        self.assertEqual(self.fs.getsize("/photos/missing.jpg"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
