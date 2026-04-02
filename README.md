# ftp-swift-gateway

An FTP server that translates standard FTP protocol commands into OpenStack Swift object storage API calls. Any FTP client — FileZilla, `lftp`, Python's `ftplib`, `curl` — can connect and interact with Swift containers and objects as if they were directories and files.

Built as part of graduate research in Network Security at San Jose State University, exploring how legacy protocol interfaces can be bridged to modern cloud infrastructure.

---

## The problem this solves

OpenStack Swift is a scalable object storage system with an HTTP-based API. Plenty of tooling, automation scripts, and workflows still speak FTP. This gateway sits between the two: FTP clients connect to it on port 2121, and it transparently proxies their commands to a Swift cluster running on AWS or anywhere else.

No changes needed on the client side. No Swift SDK. Just standard FTP.

---

## FTP → Swift command mapping

| FTP Command | Swift Operation |
|-------------|----------------|
| `LIST` | `GET /v1/AUTH_.../container` (list objects) |
| `RETR` | `GET /v1/AUTH_.../container/object` (download) |
| `STOR` | `PUT /v1/AUTH_.../container/object` (upload) |
| `DELE` | `DELETE /v1/AUTH_.../container/object` |
| `MKD`  | `PUT /v1/AUTH_.../container` (create container) |
| `RMD`  | `DELETE /v1/AUTH_.../container` |
| `SIZE` | `HEAD /v1/AUTH_.../container/object` |
| `RNFR`/`RNTO` | Copy object → delete source (Swift has no native rename) |

FTP paths map to Swift paths as:

```
/                          → account root (lists all containers)
/container-name/           → container root (lists objects)
/container-name/path/file  → object within container
```

---

## Quick Start

### With Docker Compose (includes a local Swift instance)

```bash
git clone https://github.com/jmhatre/ftp-swift-gateway
cd ftp-swift-gateway
docker compose up -d
```

This starts:
- A local Swift All-in-One instance on port 8080
- The FTP gateway on port 2121

Connect with any FTP client:

```bash
# Using lftp
lftp -u test:tester -p 2121 localhost

# Using curl
curl ftp://test:tester@localhost:2121/

# Using Python
python3 -c "
import ftplib
ftp = ftplib.FTP()
ftp.connect('localhost', 2121)
ftp.login('test:tester', 'testing')
print(ftp.nlst())
ftp.quit()
"
```

### Against a real Swift cluster

```bash
pip install -r requirements.txt

python ftp_swift_server.py \
  --host 0.0.0.0 \
  --port 2121 \
  --swift-url http://your-swift-cluster/auth/v1.0 \
  --swift-user youruser \
  --swift-key yourpassword
```

Or with environment variables:

```bash
export SWIFT_URL=http://your-swift-cluster/auth/v1.0
export SWIFT_USER=youruser
export SWIFT_KEY=yourpassword
python ftp_swift_server.py
```

### Against AWS S3 (S3-compatible mode)

Swift's API is compatible with several S3-compatible storage backends (e.g., MinIO). Point `--swift-url` at your S3-compatible endpoint and set `--auth-version 3` for Keystone v3 auth.

---

## Architecture

```
FTP Client (FileZilla, lftp, curl, ftplib)
        │
        │  FTP Protocol (port 2121)
        ▼
┌───────────────────────────────────┐
│  FTP-Swift Gateway                │
│                                   │
│  SwiftFTPHandler                  │
│  (pyftpdlib FTP server)           │
│         │                         │
│  SwiftFS                          │
│  (virtual filesystem layer)       │
│  • _parse_path()                  │
│    /container/obj → (container, obj)│
│  • listdir() → list_objects()     │
│  • open()    → get_object()       │
│  • mkstemp() + on_file_received() │
│              → put_object()       │
│  • remove()  → delete_object()    │
│         │                         │
│  SwiftClient                      │
│  (python-swiftclient wrapper)     │
└───────────┬───────────────────────┘
            │  OpenStack Swift HTTP API
            ▼
    Swift Object Storage
    (local, AWS, or any Swift endpoint)
```

The key design decision: **pyftpdlib's `AbstractedFS`** lets you swap out the real filesystem for any storage backend. `SwiftFS` overrides `listdir`, `open`, `mkdir`, `remove`, `rename`, and `isfile`/`isdir` to call Swift instead of the local disk.

Uploads are handled in two steps: pyftpdlib writes the incoming file to a temp file, then `on_file_received` pushes it to Swift and cleans up.

---

## Running tests

Tests use `unittest.mock` to stub Swift API calls — no live cluster needed.

```bash
pip install pytest
pytest test_ftp_swift.py -v
```

The test suite covers:
- All `SwiftClient` operations (list, get, put, delete, head, copy)
- `_parse_path` with every path shape (`/`, `/container`, `/container/obj`, nested)
- All `SwiftFS` filesystem operations and their Swift call mappings
- Error handling (missing objects, permission errors)

---

## Configuration

| Flag | Env Var | Default | Description |
|------|---------|---------|-------------|
| `--host` | `FTP_HOST` | `0.0.0.0` | FTP listen address |
| `--port` | `FTP_PORT` | `2121` | FTP control port |
| `--swift-url` | `SWIFT_URL` | — | Swift auth URL (required) |
| `--swift-user` | `SWIFT_USER` | — | Swift username (required) |
| `--swift-key` | `SWIFT_KEY` | — | Swift password/key (required) |
| `--auth-version` | `SWIFT_AUTH_VERSION` | `1` | Swift auth version (1 or 3) |
| `--passive-start` | — | `60000` | Passive mode port range start |
| `--passive-end` | — | `60100` | Passive mode port range end |

---

## Background

This project came out of a graduate networking course at SJSU focused on cloud infrastructure and protocol bridging. The original implementation used a local OpenStack deployment on AWS and a bare Python socket server. This version uses `pyftpdlib` for a proper RFC-compliant FTP implementation and `python-swiftclient` for authenticated Swift API access.

---

## License

MIT
