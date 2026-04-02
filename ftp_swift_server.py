"""
ftp_swift_server.py
─────────────────────────────────────────────────────────────────────────────
An FTP server that translates standard FTP protocol commands into OpenStack
Swift object storage API calls.

Any FTP client (FileZilla, lftp, Python ftplib, curl) can connect and interact
with Swift containers/objects as if they were directories and files.

FTP command → Swift operation mapping:
  LIST  → list objects in container (directory listing)
  RETR  → download object (GET)
  STOR  → upload object (PUT)
  DELE  → delete object (DELETE)
  MKD   → create container
  RMD   → delete container
  CWD   → change active container/prefix
  PWD   → show current container/prefix
  SIZE  → get object size (HEAD)
  RNFR/RNTO → copy then delete (Swift has no native rename)

Usage:
  python ftp_swift_server.py --host 0.0.0.0 --port 2121 \
      --swift-url http://localhost:8080/v1/AUTH_myproject \
      --swift-user myuser --swift-key mypassword

Or via environment variables:
  SWIFT_URL, SWIFT_USER, SWIFT_KEY, FTP_HOST, FTP_PORT, FTP_PASSIVE_PORTS
"""

import os
import io
import logging
import argparse
import tempfile
from pathlib import Path
from typing import Optional

import swiftclient
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import FTPServer
from pyftpdlib.filesystems import AbstractedFS
from pyftpdlib.authorizers import DummyAuthorizer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
log = logging.getLogger("ftp-swift")


# ─── Swift Client Helper ──────────────────────────────────────────────────────

class SwiftClient:
    """
    Thin wrapper around python-swiftclient.
    Handles authentication and translates FTP path concepts
    (container/prefix) into Swift API calls.
    """

    def __init__(self, auth_url: str, user: str, key: str,
                 auth_version: str = "1"):
        self.auth_url = auth_url
        self.user = user
        self.key = key
        self.auth_version = auth_version
        self._conn = None

    def _get_conn(self) -> swiftclient.Connection:
        if self._conn is None:
            self._conn = swiftclient.Connection(
                authurl=self.auth_url,
                user=self.user,
                key=self.key,
                auth_version=self.auth_version,
                retries=3,
            )
        return self._conn

    def list_containers(self) -> list[dict]:
        """List all containers (FTP root directory listing)."""
        try:
            _, containers = self._get_conn().get_account()
            return containers
        except swiftclient.ClientException as e:
            log.error("list_containers failed: %s", e)
            return []

    def list_objects(self, container: str, prefix: str = "") -> list[dict]:
        """List objects in a container, optionally filtered by prefix."""
        try:
            _, objects = self._get_conn().get_container(
                container,
                prefix=prefix,
                delimiter="/",
            )
            return objects
        except swiftclient.ClientException as e:
            log.error("list_objects failed (%s/%s): %s", container, prefix, e)
            return []

    def get_object(self, container: str, obj_name: str) -> Optional[bytes]:
        """Download an object from Swift. Returns raw bytes or None."""
        try:
            _, content = self._get_conn().get_object(container, obj_name)
            return content
        except swiftclient.ClientException as e:
            log.error("get_object failed (%s/%s): %s", container, obj_name, e)
            return None

    def put_object(self, container: str, obj_name: str,
                   data: bytes, content_type: str = "application/octet-stream"):
        """Upload an object to Swift."""
        try:
            self._get_conn().put_object(
                container, obj_name,
                contents=data,
                content_type=content_type,
            )
            log.info("PUT %s/%s (%d bytes)", container, obj_name, len(data))
            return True
        except swiftclient.ClientException as e:
            log.error("put_object failed (%s/%s): %s", container, obj_name, e)
            return False

    def delete_object(self, container: str, obj_name: str) -> bool:
        """Delete an object from Swift."""
        try:
            self._get_conn().delete_object(container, obj_name)
            log.info("DELETE %s/%s", container, obj_name)
            return True
        except swiftclient.ClientException as e:
            log.error("delete_object failed (%s/%s): %s", container, obj_name, e)
            return False

    def head_object(self, container: str, obj_name: str) -> Optional[dict]:
        """Get object metadata (size, content-type, last-modified)."""
        try:
            headers = self._get_conn().head_object(container, obj_name)
            return headers
        except swiftclient.ClientException as e:
            log.error("head_object failed (%s/%s): %s", container, obj_name, e)
            return None

    def create_container(self, container: str) -> bool:
        """Create a Swift container (FTP MKD)."""
        try:
            self._get_conn().put_container(container)
            log.info("Created container: %s", container)
            return True
        except swiftclient.ClientException as e:
            log.error("create_container failed (%s): %s", container, e)
            return False

    def delete_container(self, container: str) -> bool:
        """Delete an empty Swift container (FTP RMD)."""
        try:
            self._get_conn().delete_container(container)
            log.info("Deleted container: %s", container)
            return True
        except swiftclient.ClientException as e:
            log.error("delete_container failed (%s): %s", container, e)
            return False

    def copy_object(self, src_container: str, src_obj: str,
                    dst_container: str, dst_obj: str) -> bool:
        """Copy an object (used for rename: copy then delete)."""
        try:
            self._get_conn().copy_object(
                src_container, src_obj,
                destination=f"/{dst_container}/{dst_obj}"
            )
            return True
        except swiftclient.ClientException as e:
            log.error("copy_object failed: %s", e)
            return False


# ─── Virtual Filesystem: FTP path ↔ Swift path ────────────────────────────────

class SwiftFS(AbstractedFS):
    """
    Maps FTP filesystem operations to Swift API calls.

    FTP path structure:
      /                          → account root (list containers)
      /container/                → container root (list objects)
      /container/path/to/file    → object within container

    pyftpdlib calls these methods during FTP operations.
    """

    swift: SwiftClient = None   # injected at startup

    def _parse_path(self, ftp_path: str) -> tuple[Optional[str], str]:
        """
        Parse an FTP path into (container, object_name).
        '/'               → (None, '')
        '/mybucket'       → ('mybucket', '')
        '/mybucket/a/b/c' → ('mybucket', 'a/b/c')
        """
        parts = ftp_path.strip("/").split("/", 1)
        if not parts[0]:
            return None, ""
        container = parts[0]
        obj_name = parts[1] if len(parts) > 1 else ""
        return container, obj_name

    def listdir(self, path: str) -> list[str]:
        container, prefix = self._parse_path(path)

        if container is None:
            # Root: list containers
            return [c["name"] for c in SwiftFS.swift.list_containers()]

        objects = SwiftFS.swift.list_objects(container, prefix)
        names = []
        for obj in objects:
            # Subdirectory pseudo-entries have 'subdir' key
            if "subdir" in obj:
                subdir = obj["subdir"].rstrip("/")
                if prefix:
                    subdir = subdir[len(prefix):]
                names.append(subdir.strip("/"))
            else:
                name = obj["name"]
                if prefix:
                    name = name[len(prefix):]
                names.append(name.lstrip("/"))
        return names

    def listdirinfo(self, path: str):
        """Yield (name, stat_dict) tuples for LIST command."""
        container, prefix = self._parse_path(path)

        if container is None:
            for c in SwiftFS.swift.list_containers():
                yield c["name"], {
                    "st_mode": 0o755 | 0o040000,  # drwxr-xr-x
                    "st_size": 0,
                    "st_mtime": 0,
                    "st_nlink": 2,
                }
            return

        for obj in SwiftFS.swift.list_objects(container, prefix):
            if "subdir" in obj:
                name = obj["subdir"].rstrip("/")
                if prefix:
                    name = name[len(prefix):].strip("/")
                yield name, {
                    "st_mode": 0o755 | 0o040000,
                    "st_size": 0,
                    "st_mtime": 0,
                    "st_nlink": 2,
                }
            else:
                name = obj["name"]
                if prefix:
                    name = name[len(prefix):].lstrip("/")
                import time, calendar
                try:
                    from email.utils import parsedate
                    ts = calendar.timegm(parsedate(obj.get("last_modified", "")))
                except Exception:
                    ts = 0
                yield name, {
                    "st_mode": 0o644 | 0o100000,  # -rw-r--r--
                    "st_size": obj.get("bytes", 0),
                    "st_mtime": ts,
                    "st_nlink": 1,
                }

    def isfile(self, path: str) -> bool:
        container, obj_name = self._parse_path(path)
        if not container or not obj_name:
            return False
        headers = SwiftFS.swift.head_object(container, obj_name)
        return headers is not None

    def isdir(self, path: str) -> bool:
        if path in ("/", ""):
            return True
        container, obj_name = self._parse_path(path)
        if container and not obj_name:
            # Check if container exists
            containers = SwiftFS.swift.list_containers()
            return any(c["name"] == container for c in containers)
        return False

    def getsize(self, path: str) -> int:
        container, obj_name = self._parse_path(path)
        if not container or not obj_name:
            return 0
        headers = SwiftFS.swift.head_object(container, obj_name)
        if headers:
            return int(headers.get("content-length", 0))
        return 0

    def getmtime(self, path: str) -> float:
        container, obj_name = self._parse_path(path)
        if not container or not obj_name:
            return 0.0
        headers = SwiftFS.swift.head_object(container, obj_name)
        if headers:
            try:
                return float(headers.get("x-timestamp", 0))
            except (ValueError, TypeError):
                return 0.0
        return 0.0

    def open(self, path: str, mode: str):
        """Called for RETR (download). Returns a file-like object."""
        container, obj_name = self._parse_path(path)
        if not container or not obj_name:
            raise FileNotFoundError(path)
        data = SwiftFS.swift.get_object(container, obj_name)
        if data is None:
            raise FileNotFoundError(path)
        return io.BytesIO(data)

    def mkstemp(self, suffix="", prefix="", dir=None, mode="wb"):
        """Called for STOR (upload). Returns a temp file + its path."""
        # We write to a temp file, then push to Swift on close
        fd, tmp_path = tempfile.mkstemp(suffix=suffix, prefix=prefix)
        return os.fdopen(fd, mode), tmp_path

    def rename(self, src: str, dst: str) -> None:
        """RNFR/RNTO: Swift has no native rename, so copy then delete."""
        src_container, src_obj = self._parse_path(src)
        dst_container, dst_obj = self._parse_path(dst)
        if not src_container or not src_obj:
            raise PermissionError("Cannot rename containers")
        ok = SwiftFS.swift.copy_object(src_container, src_obj,
                                       dst_container or src_container,
                                       dst_obj or src_obj)
        if ok:
            SwiftFS.swift.delete_object(src_container, src_obj)

    def remove(self, path: str) -> None:
        """DELE: delete an object."""
        container, obj_name = self._parse_path(path)
        if not container or not obj_name:
            raise PermissionError("Cannot delete containers via DELE")
        SwiftFS.swift.delete_object(container, obj_name)

    def mkdir(self, path: str) -> None:
        """MKD: create a container."""
        container, obj_name = self._parse_path(path)
        if obj_name:
            # Creating a pseudo-directory inside a container
            # Swift doesn't need explicit directory creation
            return
        if container:
            SwiftFS.swift.create_container(container)

    def rmdir(self, path: str) -> None:
        """RMD: delete an empty container."""
        container, obj_name = self._parse_path(path)
        if obj_name:
            raise PermissionError("Use DELE to remove objects, not RMD")
        if container:
            SwiftFS.swift.delete_container(container)


# ─── Custom FTP Handler ────────────────────────────────────────────────────────

class SwiftFTPHandler(FTPHandler):
    """
    Extends pyftpdlib's handler to intercept STOR completion
    and push the temp file to Swift.
    """
    abstracted_fs = SwiftFS

    def on_file_received(self, file_path: str):
        """
        Called by pyftpdlib after a STOR upload finishes writing to disk.
        We take the temp file and push it to Swift, then clean up.
        """
        ftp_path = self.fs.fs2ftp(file_path)
        container, obj_name = self.fs._parse_path(ftp_path)

        if not container or not obj_name:
            log.warning("Could not determine Swift path for upload: %s", ftp_path)
            return

        try:
            with open(file_path, "rb") as f:
                data = f.read()
            ok = SwiftFS.swift.put_object(container, obj_name, data)
            if ok:
                log.info("Uploaded %s → swift://%s/%s", file_path, container, obj_name)
            else:
                log.error("Failed to upload %s to Swift", ftp_path)
        finally:
            try:
                os.remove(file_path)
            except OSError:
                pass


# ─── Server Entry Point ───────────────────────────────────────────────────────

def build_server(host: str, port: int, swift_url: str,
                 swift_user: str, swift_key: str,
                 passive_ports: tuple[int, int] = (60000, 60100),
                 auth_version: str = "1") -> FTPServer:

    # Wire up the Swift client into the filesystem class
    SwiftFS.swift = SwiftClient(swift_url, swift_user, swift_key, auth_version)

    # Single authorizer — credentials are validated by Swift at connection
    # time, so we use a passthrough authorizer here and let Swift reject bad creds.
    authorizer = DummyAuthorizer()
    authorizer.add_user(
        swift_user, swift_key,
        homedir="/",
        perm="elradfmwMT",  # full permissions
    )
    authorizer.add_anonymous("/", perm="elr")  # read-only anonymous

    handler = SwiftFTPHandler
    handler.authorizer = authorizer
    handler.passive_ports = range(*passive_ports)
    handler.banner = "FTP-Swift Gateway — OpenStack Swift object storage via FTP"
    handler.abstracted_fs = SwiftFS

    server = FTPServer((host, port), handler)
    server.max_cons = 50
    server.max_cons_per_ip = 5
    return server


def main():
    parser = argparse.ArgumentParser(
        description="FTP server that proxies to OpenStack Swift object storage"
    )
    parser.add_argument("--host",          default=os.environ.get("FTP_HOST", "0.0.0.0"))
    parser.add_argument("--port",          default=int(os.environ.get("FTP_PORT", 2121)), type=int)
    parser.add_argument("--swift-url",     default=os.environ.get("SWIFT_URL", ""),
                        help="Swift auth URL, e.g. http://localhost:8080/auth/v1.0")
    parser.add_argument("--swift-user",    default=os.environ.get("SWIFT_USER", ""))
    parser.add_argument("--swift-key",     default=os.environ.get("SWIFT_KEY", ""))
    parser.add_argument("--auth-version",  default=os.environ.get("SWIFT_AUTH_VERSION", "1"))
    parser.add_argument("--passive-start", default=60000, type=int)
    parser.add_argument("--passive-end",   default=60100, type=int)
    args = parser.parse_args()

    if not args.swift_url:
        parser.error("--swift-url is required (or set SWIFT_URL env var)")
    if not args.swift_user:
        parser.error("--swift-user is required (or set SWIFT_USER env var)")

    log.info("Starting FTP-Swift Gateway")
    log.info("  FTP  : %s:%d", args.host, args.port)
    log.info("  Swift: %s", args.swift_url)
    log.info("  User : %s", args.swift_user)

    server = build_server(
        host=args.host,
        port=args.port,
        swift_url=args.swift_url,
        swift_user=args.swift_user,
        swift_key=args.swift_key,
        passive_ports=(args.passive_start, args.passive_end),
        auth_version=args.auth_version,
    )

    log.info("FTP-Swift Gateway listening on %s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down.")
        server.close_all()


if __name__ == "__main__":
    main()
