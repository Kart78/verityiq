"""Connection test must answer before the hosting platform cuts the request off."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.connectors.databricks import DatabricksConnector

CFG = {"server_hostname": "x.cloud.databricks.com", "http_path": "/sql/1.0/warehouses/1", "access_token": "t", "test_wait": 0.5}


class Cur:
    def __init__(self, delay, rows):
        self.delay, self.rows, self.description, self.cancelled = delay, rows, [("catalog",), ("usr",)], False

    def execute(self, sql, params=None):
        end = time.time() + self.delay
        while time.time() < end and not self.cancelled:
            time.sleep(0.02)

    def fetchall(self):
        return self.rows

    def cancel(self):
        self.cancelled = True

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_slow_warehouse_reports_starting_instead_of_hanging():
    cur = Cur(5, [("main", "sp@x")])
    t0 = time.time()
    r = DatabricksConnector(CFG, connect_fn=lambda: Conn(cur)).test_connection()
    assert time.time() - t0 < 2
    assert not r.ok and "Signed in" in r.message and "starting" in r.message
    time.sleep(0.1)
    assert cur.cancelled                                   # the queued query is cancelled


def test_fast_warehouse_connects():
    r = DatabricksConnector(CFG, connect_fn=lambda: Conn(Cur(0, [("main", "sp@x")]))).test_connection()
    assert r.ok and "sp@x" in r.message


def test_unreachable_host_says_so():
    def never():
        time.sleep(5)
    r = DatabricksConnector(CFG, connect_fn=never).test_connection()
    assert not r.ok and "No answer from x.cloud.databricks.com" in r.message


def test_saving_settings_clears_old_status():
    from fastapi.testclient import TestClient
    from app.main import app, svc
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    svc.store.set_connection(pid, "data", False, "old failure", "LIVE")
    r = c.patch(f"/api/environments/{pid}/settings", json={"data": {"platform": "databricks", "server_hostname": "h.cloud.databricks.com",
                                                                    "http_path": "/sql/1.0/warehouses/1"}})
    assert r.status_code == 200, r.text
    assert "data" not in svc.store.connections(pid)
