"""Durable state for hosted (serverless) deployments.

On Vercel only /tmp is writable, and every instance has its own /tmp: a project uploaded to one instance is unknown to
the next one, and everything is lost when an instance is recycled. This module keeps one encrypted snapshot of the app
state - the SQLite database, the uploaded projects and the secrets file - in a private Vercel Blob store:

* after every successful change (POST/PUT/PATCH/DELETE on /api), the snapshot is written;
* before serving an /api request, an instance compares the stored snapshot's version (etag) with the one it holds and
  restores the newer snapshot when another instance has written since.

The snapshot is encrypted (Fernet: AES-128-CBC + HMAC-SHA256) with a key derived from BIQA_STATE_KEY, so the blob
store never holds readable data or secrets. Turned on only when BLOB_READ_WRITE_TOKEN (or VERCEL_OIDC_TOKEN with a
Blob store linked to the project) and BIQA_STATE_KEY are set; otherwise every call is a no-op and the app runs as
before. Last writer wins: fine for the single-team use the hosted demo is meant for.
"""
from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional, Protocol

log = logging.getLogger("verityiq.persist")

BLOB_PATH = "verityiq/state-v1.bin"
CHECK_EVERY = 2.0                       # seconds between version checks per instance
MAX_SNAPSHOT = 200 * 1024 * 1024        # never write a snapshot larger than this (bytes, encrypted)
SKIP_SUFFIXES = (".cache.duckdb", ".cache.duckdb.wal", "-journal", "-wal", "-shm")


class Backend(Protocol):
    def head(self) -> Optional[str]: ...                 # etag of the stored snapshot, None when there is none
    def get(self) -> tuple[bytes, str]: ...              # (data, etag)
    def put(self, data: bytes) -> str: ...               # returns the new etag


class VercelBlobBackend:
    def __init__(self, path: str = BLOB_PATH):
        from vercel.blob import sync as blob
        from vercel.blob import BlobNotFoundError
        self._blob, self._missing, self.path = blob, BlobNotFoundError, path

    def head(self) -> Optional[str]:
        try:
            return self._blob.head_blob(self.path).etag
        except self._missing:
            return None

    def get(self) -> tuple[bytes, str]:
        r = self._blob.get_blob(self.path, access="private")
        etag = getattr(r, "etag", None) or getattr(getattr(r, "blob", None), "etag", None) or self.head() or ""
        return bytes(r.body), etag

    def put(self, data: bytes) -> str:
        r = self._blob.put_blob(self.path, data, access="private", allow_overwrite=True,
                                content_type="application/octet-stream", cache_control_max_age=60)
        return r.etag


class FolderBackend:
    """Snapshot in a shared folder (BIQA_STATE_DIR): several self-hosted instances on one network drive, and tests."""
    def __init__(self, folder: Path):
        self.file = Path(folder) / "state-v1.bin"
        self.file.parent.mkdir(parents=True, exist_ok=True)

    def head(self) -> Optional[str]:
        return hashlib.sha256(self.file.read_bytes()).hexdigest()[:32] if self.file.exists() else None

    def get(self) -> tuple[bytes, str]:
        data = self.file.read_bytes()
        return data, hashlib.sha256(data).hexdigest()[:32]

    def put(self, data: bytes) -> str:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, self.file)                       # atomic: readers never see half a snapshot
        return hashlib.sha256(data).hexdigest()[:32]


def _fernet(secret: str):
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("verityiq-state:" + secret).encode()).digest()))


class StateSync:
    def __init__(self, svc, db_path: Path, projects_dir: Path, secrets_file: Optional[Path],
                 backend: Optional[Backend] = None, key: Optional[str] = None):
        self.svc, self.db_path, self.projects_dir, self.secrets_file = svc, db_path, projects_dir, secrets_file
        self.key = key if key is not None else os.environ.get("BIQA_STATE_KEY", "")
        self.backend = backend
        self.etag: Optional[str] = None
        self.last_check = 0.0
        self.last_error: Optional[str] = None
        self._lock = threading.RLock()
        if self.backend is None and self.key and os.environ.get("BIQA_STATE_DIR"):
            self.backend = FolderBackend(Path(os.environ["BIQA_STATE_DIR"]))
        if self.backend is None and self.key and os.environ.get("VERCEL") and \
                (os.environ.get("BLOB_READ_WRITE_TOKEN") or os.environ.get("VERCEL_OIDC_TOKEN")):
            try:
                self.backend = VercelBlobBackend()
            except Exception as e:                       # SDK missing: run without persistence, say why
                self.last_error = f"Vercel Blob SDK unavailable: {e}"
                log.warning(self.last_error)

    @property
    def enabled(self) -> bool:
        return bool(self.backend and self.key)

    def status(self) -> dict:
        return {"persistent": self.enabled, "error": self.last_error}

    # ------------------------------------------------------------------ snapshot
    def _pack(self) -> bytes:
        buf = io.BytesIO()
        with tempfile.TemporaryDirectory() as tmp:
            db_copy = Path(tmp) / "biqa.db"
            dst = sqlite3.connect(db_copy)
            store = self.svc.store
            with store._lock:                             # consistent copy of the live database
                store._con.backup(dst)
            dst.close()
            with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tar:
                tar.add(db_copy, arcname="db/biqa.db")
                if self.projects_dir.exists():
                    for f in sorted(self.projects_dir.rglob("*")):
                        if f.is_file() and not f.name.endswith(SKIP_SUFFIXES):
                            tar.add(f, arcname="projects/" + f.relative_to(self.projects_dir).as_posix())
                if self.secrets_file and self.secrets_file.exists():
                    tar.add(self.secrets_file, arcname="secrets/secrets.json")
        return _fernet(self.key).encrypt(buf.getvalue())

    def _unpack(self, data: bytes) -> None:
        raw = _fernet(self.key).decrypt(data)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
                for m in tar.getmembers():                # only plain files inside the snapshot folders
                    p = Path(m.name)
                    if not m.isfile() or p.is_absolute() or ".." in p.parts or p.parts[0] not in ("db", "projects", "secrets"):
                        raise ValueError(f"unexpected entry in state snapshot: {m.name}")
                tar.extractall(root, filter="data")
            src_db = root / "db" / "biqa.db"
            if src_db.exists():
                src = sqlite3.connect(src_db)
                store = self.svc.store
                with store._lock:                         # load into the open connection (keeps it valid)
                    src.backup(store._con)
                src.close()
            new_projects = root / "projects"
            if self.projects_dir.exists():
                shutil.rmtree(self.projects_dir)
            if new_projects.exists():
                shutil.copytree(new_projects, self.projects_dir)
            else:
                self.projects_dir.mkdir(parents=True, exist_ok=True)
            if self.secrets_file:
                s = root / "secrets" / "secrets.json"
                if s.exists():
                    self.secrets_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(s, self.secrets_file)
                    os.chmod(self.secrets_file, 0o600)
        self.svc.reload()

    # ------------------------------------------------------------------ public
    def ensure_fresh(self, force: bool = False) -> None:
        """Restore the stored snapshot if it is newer than what this instance holds."""
        if not self.enabled:
            return
        if not force and time.monotonic() - self.last_check < CHECK_EVERY:
            return
        with self._lock:
            try:
                etag = self.backend.head()
                self.last_check = time.monotonic()
                if etag and etag != self.etag:
                    data, got = self.backend.get()
                    self._unpack(data)
                    self.etag = got or etag
                    log.info("restored state snapshot %s", self.etag)
                self.last_error = None
            except Exception as e:                        # never fail the request over sync
                self.last_error = f"restore failed: {type(e).__name__}: {e}"
                log.warning(self.last_error)

    def save(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            try:
                data = self._pack()
                if len(data) > MAX_SNAPSHOT:
                    self.last_error = f"state snapshot too large to save ({len(data) // (1024 * 1024)} MB)"
                    log.warning(self.last_error)
                    return
                self.etag = self.backend.put(data)
                self.last_check = time.monotonic()
                self.last_error = None
            except Exception as e:
                self.last_error = f"save failed: {type(e).__name__}: {e}"
                log.warning(self.last_error)
