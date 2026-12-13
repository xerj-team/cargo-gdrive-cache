#!/usr/bin/env python3
"""
Local WebDAV cache bridge for sccache backed by Google Drive API v3.

Supports authentication via:
  1. Standard Google Application Default Credentials (`gcloud auth application-default login`
     with `https://www.googleapis.com/auth/drive.file`), OR
  2. `google-colab-cli` OAuth2 credentials (if installed in the Python environment).

Architecture:
  - Binds strictly to 127.0.0.1:18765 (loopback only).
  - Tier 1: Bounded local SSD hot LRU cache (~/.cache/gdrive-sccache-hot, default 4 GiB).
    PUT returns immediately after atomic local write; background workers upload to Google Drive.
  - Tier 2: Google Drive folder `rust-sccache` (isolated under `drive.file` scope) using
    `X-Goog-User-Project` quota header.
  - Cold GETs fetch transparently from Google Drive and repopulate the local hot cache.
"""

import hashlib
import json
import logging
import os
import queue
import signal
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

BIND_HOST = os.environ.get("GDRIVE_SCCACHE_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("GDRIVE_SCCACHE_PORT", "18765"))
QUOTA_PROJECT = os.environ.get("GDRIVE_SCCACHE_PROJECT", "")
DRIVE_FOLDER_NAME = os.environ.get("GDRIVE_SCCACHE_FOLDER", "rust-sccache")
HOT_DIR = Path(os.environ.get("GDRIVE_SCCACHE_HOT_DIR", str(Path.home() / ".cache/gdrive-sccache-hot")))
DB_PATH = Path(os.environ.get("GDRIVE_SCCACHE_DB", str(Path.home() / ".cache/gdrive-sccache-index.db")))
MAX_LOCAL_BYTES = int(os.environ.get("GDRIVE_SCCACHE_MAX_LOCAL_BYTES", str(4 * 1024 * 1024 * 1024)))
UPLOAD_WORKERS = int(os.environ.get("GDRIVE_SCCACHE_WORKERS", "4"))
AUTH_MODE = os.environ.get("GDRIVE_SCCACHE_AUTH", "auto")  # auto | adc | colab

DRIVE_SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/cloud-platform",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("gdrive-sccache")


class DriveAuth:
    """Thread-safe Google OAuth bearer token provider (ADC or google-colab-cli)."""

    def __init__(self, quota_project: str, mode: str = "auto"):
        self._lock = threading.Lock()
        self._creds = None
        self._quota_project = quota_project
        self._mode = mode
        self._last_refresh = 0.0

    def _load_creds(self):
        errors = []
        if self._mode in ("auto", "adc"):
            try:
                import google.auth
                creds, proj = google.auth.default(scopes=DRIVE_SCOPES)
                if not self._quota_project and proj:
                    self._quota_project = proj
                log.info("Loaded Google Application Default Credentials (quota_project=%s)", self._quota_project)
                return creds
            except Exception as exc:
                errors.append(f"ADC: {exc}")
                if self._mode == "adc":
                    raise
        if self._mode in ("auto", "colab"):
            try:
                from colab_cli.auth import AuthProvider, get_credentials
                session = get_credentials(provider=AuthProvider.OAUTH2)
                log.info("Loaded google-colab-cli OAuth2 credentials (quota_project=%s)", self._quota_project)
                return session.credentials
            except Exception as exc:
                errors.append(f"colab-cli: {exc}")
        raise RuntimeError("Could not load Google credentials: " + "; ".join(errors))

    def _ensure_token(self, force_refresh: bool = False) -> str:
        from google.auth.transport.requests import Request

        if self._creds is None:
            self._creds = self._load_creds()
        now = time.time()
        if force_refresh or not self._creds.valid or self._creds.expired or (now - self._last_refresh > 2400):
            self._creds.refresh(Request())
            self._last_refresh = now
        return self._creds.token

    def headers(self, force_refresh: bool = False) -> dict:
        with self._lock:
            token = self._ensure_token(force_refresh=force_refresh)
            project = self._quota_project
        h = {"Authorization": f"Bearer {token}"}
        if project:
            h["X-Goog-User-Project"] = project
        return h


class DriveClient:
    """Minimal, resilient Google Drive API v3 client for cache object storage."""

    API_BASE = "https://www.googleapis.com/drive/v3"
    UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"

    def __init__(self, auth: DriveAuth, folder_name: str):
        self.auth = auth
        self.folder_name = folder_name
        self._local = threading.local()
        self.folder_id = self._ensure_folder(folder_name)
        log.info("Google Drive root folder '%s' ready (id=%s)", folder_name, self.folder_id)

    def _http(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16)
            s.mount("https://", adapter)
            self._local.session = s
        return s

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        extra_headers = kwargs.pop("headers", None) or {}
        timeout = kwargs.pop("timeout", 60)
        last_exc = None
        for attempt in range(5):
            headers = self.auth.headers(force_refresh=(attempt > 0))
            headers.update(extra_headers)
            try:
                resp = self._http().request(method, url, headers=headers, timeout=timeout, **kwargs)
                if resp.status_code == 401 and attempt < 4:
                    continue
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(min(10.0, 0.5 * (2 ** attempt)))
                    continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < 4:
                    time.sleep(min(10.0, 0.5 * (2 ** attempt)))
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Drive API request failed: {method} {url}")

    def _ensure_folder(self, name: str) -> str:
        safe = name.replace("'", "\\'")
        q = f"name = '{safe}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        r = self._request("GET", f"{self.API_BASE}/files", params={"q": q, "fields": "files(id,name)", "pageSize": 10})
        r.raise_for_status()
        files = r.json().get("files", [])
        if files:
            return files[0]["id"]
        meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
        r2 = self._request("POST", f"{self.API_BASE}/files", json=meta, params={"fields": "id"})
        r2.raise_for_status()
        return r2.json()["id"]

    def list_all_files(self) -> list[tuple[str, str, int]]:
        out = []
        page_token = None
        q = f"'{self.folder_id}' in parents and trashed = false"
        while True:
            params = {
                "q": q,
                "fields": "nextPageToken,files(id,name,size)",
                "pageSize": 1000,
            }
            if page_token:
                params["pageToken"] = page_token
            r = self._request("GET", f"{self.API_BASE}/files", params=params)
            r.raise_for_status()
            body = r.json()
            for f in body.get("files", []):
                out.append((f["name"], f["id"], int(f.get("size") or 0)))
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        return out

    def find_file(self, name: str) -> tuple[str, int] | None:
        safe = name.replace("'", "\\'")
        q = f"name = '{safe}' and '{self.folder_id}' in parents and trashed = false"
        r = self._request("GET", f"{self.API_BASE}/files", params={"q": q, "fields": "files(id,size)", "pageSize": 1})
        r.raise_for_status()
        files = r.json().get("files", [])
        if not files:
            return None
        return files[0]["id"], int(files[0].get("size") or 0)

    def upload_file(self, name: str, local_path: Path, existing_id: str | None = None) -> str:
        size = local_path.stat().st_size
        meta = {"name": name} if existing_id else {"name": name, "parents": [self.folder_id]}
        method = "PATCH" if existing_id else "POST"
        if size <= 4 * 1024 * 1024:
            boundary = "===gdrive_sccache_boundary==="
            data_bytes = local_path.read_bytes()
            body = (
                f"--{boundary}\r\n"
                f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
                f"{json.dumps(meta)}\r\n"
                f"--{boundary}\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8") + data_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            url = (
                f"{self.UPLOAD_BASE}/files/{existing_id}?uploadType=multipart&fields=id"
                if existing_id
                else f"{self.UPLOAD_BASE}/files?uploadType=multipart&fields=id"
            )
            r = self._request(
                method,
                url,
                headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                data=body,
                timeout=120,
            )
            r.raise_for_status()
            return r.json()["id"]

        init_url = (
            f"{self.UPLOAD_BASE}/files/{existing_id}?uploadType=resumable&fields=id"
            if existing_id
            else f"{self.UPLOAD_BASE}/files?uploadType=resumable&fields=id"
        )
        r_init = self._request(
            method,
            init_url,
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "application/octet-stream",
                "X-Upload-Content-Length": str(size),
            },
            data=json.dumps(meta).encode("utf-8"),
            timeout=60,
        )
        r_init.raise_for_status()
        upload_uri = r_init.headers["Location"]
        with local_path.open("rb") as fh:
            r_put = self._request(
                "PUT",
                upload_uri,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                },
                data=fh,
                timeout=300,
            )
        r_put.raise_for_status()
        return r_put.json()["id"]

    def download_to(self, file_id: str, dest: Path) -> int:
        r = self._request("GET", f"{self.API_BASE}/files/{file_id}", params={"alt": "media"}, stream=True, timeout=180)
        if r.status_code == 404:
            raise FileNotFoundError(file_id)
        r.raise_for_status()
        tmp = dest.with_suffix(".dl.tmp")
        total = 0
        with tmp.open("wb") as fh:
            for chunk in r.iter_content(chunk_size=262144):
                if chunk:
                    fh.write(chunk)
                    total += len(chunk)
        os.replace(tmp, dest)
        return total

    def delete_file(self, file_id: str) -> None:
        r = self._request("DELETE", f"{self.API_BASE}/files/{file_id}")
        if r.status_code not in (200, 204, 404):
            r.raise_for_status()


class CacheStore:
    """Two-tier local LRU + Google Drive object cache."""

    def __init__(self, hot_dir: Path, db_path: Path, drive: DriveClient, max_local_bytes: int):
        self.hot_dir = hot_dir
        self.hot_dir.mkdir(parents=True, exist_ok=True)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.drive = drive
        self.max_local_bytes = max_local_bytes
        self._db_lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS objects (
                key TEXT PRIMARY KEY,
                drive_name TEXT NOT NULL,
                drive_id TEXT,
                size INTEGER NOT NULL,
                local_present INTEGER NOT NULL DEFAULT 0,
                last_used REAL NOT NULL
            )
            """
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_evict ON objects(local_present, last_used);")
        self._conn.commit()

        self._upload_q: queue.Queue[str] = queue.Queue()
        self._in_flight_uploads: set[str] = set()
        self._in_flight_lock = threading.Lock()
        self._stop = threading.Event()
        self.stats = {
            "hits_local": 0,
            "hits_drive": 0,
            "misses": 0,
            "puts": 0,
            "uploads_ok": 0,
            "upload_errors": 0,
            "evictions": 0,
        }

        self._sync_initial_drive_index()
        self._requeue_unuploaded()
        self._workers = []
        for i in range(UPLOAD_WORKERS):
            t = threading.Thread(target=self._upload_worker, name=f"upload-{i}", daemon=True)
            t.start()
            self._workers.append(t)

    @staticmethod
    def _drive_name(key: str) -> str:
        return urllib.parse.quote(key, safe="")

    def _local_path(self, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()
        sub = self.hot_dir / h[:2]
        sub.mkdir(exist_ok=True)
        return sub / h

    def _sync_initial_drive_index(self):
        try:
            remote_files = self.drive.list_all_files()
            now = time.time()
            with self._db_lock:
                for dname, fid, size in remote_files:
                    key = urllib.parse.unquote(dname)
                    lp = self._local_path(key)
                    local_present = 1 if lp.exists() else 0
                    self._conn.execute(
                        """
                        INSERT INTO objects(key, drive_name, drive_id, size, local_present, last_used)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            drive_id = excluded.drive_id,
                            size = CASE WHEN excluded.size > 0 THEN excluded.size ELSE objects.size END,
                            local_present = ?
                        """,
                        (key, dname, fid, size, local_present, now, local_present),
                    )
                self._conn.commit()
            log.info("Indexed %d existing objects from Google Drive folder '%s'", len(remote_files), self.drive.folder_name)
        except Exception as e:
            log.warning("Initial Drive index sync failed (will fall back to lazy lookup): %s", e)

    def _requeue_unuploaded(self):
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT key FROM objects WHERE local_present = 1 AND drive_id IS NULL"
            ).fetchall()
        for (key,) in rows:
            if self._local_path(key).exists():
                self._enqueue_upload(key)

    def _enqueue_upload(self, key: str):
        with self._in_flight_lock:
            if key in self._in_flight_uploads:
                return
            self._in_flight_uploads.add(key)
        self._upload_q.put(key)

    def _upload_worker(self):
        while not self._stop.is_set():
            try:
                key = self._upload_q.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                lp = self._local_path(key)
                if not lp.exists():
                    continue
                with self._db_lock:
                    row = self._conn.execute(
                        "SELECT drive_name, drive_id FROM objects WHERE key = ?", (key,)
                    ).fetchone()
                if not row:
                    continue
                dname, existing_id = row
                fid = self.drive.upload_file(dname, lp, existing_id=existing_id)
                with self._db_lock:
                    self._conn.execute("UPDATE objects SET drive_id = ? WHERE key = ?", (fid, key))
                    self._conn.commit()
                self.stats["uploads_ok"] += 1
                self._maybe_evict()
            except Exception as e:
                self.stats["upload_errors"] += 1
                log.error("Failed uploading %s to Google Drive: %s", key, e)
            finally:
                with self._in_flight_lock:
                    self._in_flight_uploads.discard(key)
                self._upload_q.task_done()

    def _maybe_evict(self):
        with self._db_lock:
            total = self._conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM objects WHERE local_present = 1"
            ).fetchone()[0]
            if total <= self.max_local_bytes:
                return
            target = int(self.max_local_bytes * 0.80)
            victims = self._conn.execute(
                """
                SELECT key, size FROM objects
                WHERE local_present = 1 AND drive_id IS NOT NULL
                ORDER BY last_used ASC
                LIMIT 2000
                """
            ).fetchall()
            evicted = []
            for key, sz in victims:
                if total <= target:
                    break
                lp = self._local_path(key)
                try:
                    if lp.exists():
                        lp.unlink()
                except OSError:
                    pass
                evicted.append((key,))
                total -= sz
            if evicted:
                self._conn.executemany("UPDATE objects SET local_present = 0 WHERE key = ?", evicted)
                self._conn.commit()
                self.stats["evictions"] += len(evicted)

    def put(self, key: str, data: bytes) -> None:
        lp = self._local_path(key)
        tmp = lp.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, lp)
        now = time.time()
        dname = self._drive_name(key)
        with self._db_lock:
            self._conn.execute(
                """
                INSERT INTO objects(key, drive_name, drive_id, size, local_present, last_used)
                VALUES (?, ?, NULL, ?, 1, ?)
                ON CONFLICT(key) DO UPDATE SET
                    size = excluded.size,
                    local_present = 1,
                    last_used = excluded.last_used
                """,
                (key, dname, len(data), now),
            )
            self._conn.commit()
        self.stats["puts"] += 1
        self._enqueue_upload(key)
        self._maybe_evict()

    def head(self, key: str) -> int | None:
        lp = self._local_path(key)
        if lp.exists():
            return lp.stat().st_size
        with self._db_lock:
            row = self._conn.execute("SELECT drive_id, size FROM objects WHERE key = ?", (key,)).fetchone()
        if row and row[0]:
            return row[1]
        found = self.drive.find_file(self._drive_name(key))
        if found:
            fid, sz = found
            with self._db_lock:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO objects(key, drive_name, drive_id, size, local_present, last_used)
                    VALUES (?, ?, ?, ?, 0, ?)
                    """,
                    (key, self._drive_name(key), fid, sz, time.time()),
                )
                self._conn.commit()
            return sz
        return None

    def get(self, key: str) -> bytes | None:
        lp = self._local_path(key)
        if lp.exists():
            now = time.time()
            with self._db_lock:
                self._conn.execute("UPDATE objects SET last_used = ?, local_present = 1 WHERE key = ?", (now, key))
                self._conn.commit()
            self.stats["hits_local"] += 1
            return lp.read_bytes()

        with self._db_lock:
            row = self._conn.execute("SELECT drive_id FROM objects WHERE key = ?", (key,)).fetchone()
        fid = row[0] if row else None
        if not fid:
            found = self.drive.find_file(self._drive_name(key))
            if found:
                fid = found[0]
        if not fid:
            self.stats["misses"] += 1
            return None

        try:
            sz = self.drive.download_to(fid, lp)
        except FileNotFoundError:
            with self._db_lock:
                self._conn.execute("DELETE FROM objects WHERE key = ?", (key,))
                self._conn.commit()
            self.stats["misses"] += 1
            return None

        now = time.time()
        with self._db_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO objects(key, drive_name, drive_id, size, local_present, last_used)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (key, self._drive_name(key), fid, sz, now),
            )
            self._conn.commit()
        self.stats["hits_drive"] += 1
        self._maybe_evict()
        return lp.read_bytes()

    def delete(self, key: str) -> None:
        lp = self._local_path(key)
        if lp.exists():
            try:
                lp.unlink()
            except OSError:
                pass
        with self._db_lock:
            row = self._conn.execute("SELECT drive_id FROM objects WHERE key = ?", (key,)).fetchone()
            self._conn.execute("DELETE FROM objects WHERE key = ?", (key,))
            self._conn.commit()
        if row and row[0]:
            try:
                self.drive.delete_file(row[0])
            except Exception as e:
                log.warning("Drive delete failed for %s: %s", key, e)

    def health(self) -> dict:
        with self._db_lock:
            local_files, local_bytes = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM objects WHERE local_present = 1"
            ).fetchone()
            drive_files, drive_bytes = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM objects WHERE drive_id IS NOT NULL"
            ).fetchone()
            total_files = self._conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0]
        return {
            "status": "ok",
            "quota_project": self.drive.auth._quota_project,
            "drive_folder": self.drive.folder_name,
            "drive_folder_id": self.drive.folder_id,
            "local_files": local_files,
            "local_bytes": local_bytes,
            "max_local_bytes": self.max_local_bytes,
            "drive_files": drive_files,
            "drive_bytes": drive_bytes,
            "total_indexed_files": total_files,
            "pending_uploads": self._upload_q.qsize(),
            **self.stats,
        }


def make_handler(store: CacheStore):
    class WebDavHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _norm_key(self) -> str:
            return urllib.parse.urlsplit(self.path).path.lstrip("/")

        def _send_empty(self, code: int, extra_headers: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def do_OPTIONS(self):
            self._send_empty(200, {"DAV": "1", "Allow": "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, PROPFIND"})

        def do_MKCOL(self):
            self._send_empty(201)

        def do_PROPFIND(self):
            href = "/" + self._norm_key()
            body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:multistatus xmlns:D="DAV:">'
                f"<D:response><D:href>{href}</D:href>"
                "<D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop>"
                "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                "</D:multistatus>"
            ).encode("utf-8")
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            key = self._norm_key()
            if not key or key.endswith("/"):
                self._send_empty(200)
                return
            sz = store.head(key)
            if sz is None:
                self._send_empty(404)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(sz))
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()

        def do_GET(self):
            key = self._norm_key()
            if key == "_health":
                body = json.dumps(store.health(), indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not key or key.endswith("/"):
                self._send_empty(200)
                return
            data = store.get(key)
            if data is None:
                self._send_empty(404)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        def do_PUT(self):
            key = self._norm_key()
            if not key or key.endswith("/"):
                self._send_empty(400)
                return
            cl = self.headers.get("Content-Length")
            if cl is not None:
                length = int(cl)
                data = self.rfile.read(length) if length > 0 else b""
            elif self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                chunks = []
                while True:
                    line = self.rfile.readline().strip()
                    if not line:
                        continue
                    chunk_len = int(line.split(b";")[0], 16)
                    if chunk_len == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(chunk_len))
                    self.rfile.readline()
                data = b"".join(chunks)
            else:
                data = b""
            store.put(key, data)
            self._send_empty(201)

        def do_DELETE(self):
            key = self._norm_key()
            if key and not key.endswith("/"):
                store.delete(key)
            self._send_empty(204)

    return WebDavHandler


def main():
    auth = DriveAuth(QUOTA_PROJECT, mode=AUTH_MODE)
    drive = DriveClient(auth, DRIVE_FOLDER_NAME)
    store = CacheStore(HOT_DIR, DB_PATH, drive, MAX_LOCAL_BYTES)
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), make_handler(store))
    server.daemon_threads = True

    def _shutdown(signum, _frame):
        log.info("Shutting down on signal %s...", signum)
        store._stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info(
        "Google Drive sccache WebDAV bridge listening on http://%s:%d (hot cap %.2f GiB)",
        BIND_HOST,
        BIND_PORT,
        MAX_LOCAL_BYTES / (1024**3),
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
