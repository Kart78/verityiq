"""Durable state snapshot (hosted deployments): pack -> encrypted store -> restore into another instance."""
import io
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app.core.persist import FolderBackend, StateSync, _fernet
from app.repository.store import Store


class FakeSvc:
    def __init__(self, db):
        self.store = Store(db)
        self.reloaded = 0

    def reload(self):
        self.reloaded += 1


def make(tmp, name, shared, key="k1"):
    d = tmp / name
    svc = FakeSvc(d / "biqa.db")
    return svc, StateSync(svc, d / "biqa.db", d / "projects", d / "secrets.json", backend=FolderBackend(shared), key=key)


def test_snapshot_moves_state_between_instances(tmp_path):
    shared = tmp_path / "shared"
    a_svc, a = make(tmp_path, "a", shared)
    b_svc, b = make(tmp_path, "b", shared)
    (tmp_path / "a" / "projects" / "p1" / "pbip").mkdir(parents=True)
    (tmp_path / "a" / "projects" / "p1" / "pbip" / "model.tmdl").write_text("table Sales")
    (tmp_path / "a" / "projects" / "p1" / "sources").mkdir()
    (tmp_path / "a" / "projects" / "p1" / "sources" / ".cache.duckdb").write_bytes(b"x" * 1000)   # never shipped
    (tmp_path / "a" / "secrets.json").write_text('{"s": "v"}')
    a_svc.store.audit("tester", "upload", "p1")
    a.save()
    assert b.etag is None
    b.ensure_fresh(force=True)
    assert (tmp_path / "b" / "projects" / "p1" / "pbip" / "model.tmdl").read_text() == "table Sales"
    assert not (tmp_path / "b" / "projects" / "p1" / "sources" / ".cache.duckdb").exists()
    assert (tmp_path / "b" / "secrets.json").read_text() == '{"s": "v"}'
    assert [r["target"] for r in b_svc.store.audit_log()] == ["p1"]
    assert b_svc.reloaded == 1
    # b writes; a picks it up; a project deleted on b disappears on a
    import shutil
    shutil.rmtree(tmp_path / "b" / "projects" / "p1")
    b_svc.store.audit("tester", "delete", "p1")
    b.save()
    a.ensure_fresh(force=True)
    assert not (tmp_path / "a" / "projects" / "p1").exists()
    assert len(a_svc.store.audit_log()) == 2
    # nothing new: no restore
    before = a_svc.reloaded
    a.ensure_fresh(force=True)
    assert a_svc.reloaded == before


def test_snapshot_is_encrypted_and_wrong_key_is_harmless(tmp_path):
    shared = tmp_path / "shared"
    a_svc, a = make(tmp_path, "a", shared, key="right")
    (tmp_path / "a" / "secrets.json").write_text('{"password": "hunter2"}')
    a.save()
    raw = (shared / "state-v1.bin").read_bytes()
    assert b"hunter2" not in raw and b"secrets" not in raw
    b_svc, b = make(tmp_path, "b", shared, key="wrong")
    b.ensure_fresh(force=True)                                # must not raise, must not restore
    assert b.last_error and "restore failed" in b.last_error
    assert not (tmp_path / "b" / "secrets.json").exists()


def test_snapshot_rejects_paths_outside_its_folders(tmp_path):
    shared = tmp_path / "shared"
    b_svc, b = make(tmp_path, "b", shared)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"evil"
        info = tarfile.TarInfo("../escape.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    FolderBackend(shared).put(_fernet("k1").encrypt(buf.getvalue()))
    b.ensure_fresh(force=True)
    assert b.last_error and "unexpected entry" in b.last_error
    assert not (tmp_path / "escape.txt").exists()


def test_disabled_without_key_or_backend(tmp_path, monkeypatch):
    monkeypatch.delenv("BIQA_STATE_DIR", raising=False)
    monkeypatch.delenv("BLOB_READ_WRITE_TOKEN", raising=False)
    svc = FakeSvc(tmp_path / "x.db")
    s = StateSync(svc, tmp_path / "x.db", tmp_path / "p", None, key="")
    assert not s.enabled
    s.save()
    s.ensure_fresh(force=True)                                # no-ops
