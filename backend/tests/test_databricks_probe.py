"""Connection test must answer before the hosting platform cuts the request off."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app.connectors.databricks import DatabricksConnector


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Warehouse REST calls never leave the test: unknown status unless a test supplies one."""
    def offline(self, method, path, timeout=15):
        raise ConnectionError("offline test")
    monkeypatch.setattr(DatabricksConnector, "_api", offline)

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


class Resp:
    def __init__(self, code, body=None, text=""):
        self.status_code, self._b, self.text = code, body or {}, text

    def json(self):
        return self._b


def conn_with(api):
    c = DatabricksConnector(dict(CFG, http_path="/sql/1.0/warehouses/3654502c98832f0d"), connect_fn=lambda: Conn(Cur(0, [("main", "sp@x")])))
    calls = []

    def fake(method, path, timeout=15):
        calls.append((method, path))
        return api(method, path)
    c._api = fake
    return c, calls


def test_stopped_warehouse_is_started_and_reported():
    c, calls = conn_with(lambda m, p: Resp(200, {"state": "STOPPED", "name": "QA WH", "cluster_size": "Small"}) if m == "GET" else Resp(200))
    r = c.test_connection()
    assert not r.ok and "was stopped" in r.message and "asked Databricks to start it" in r.message
    assert ("POST", "/api/2.0/sql/warehouses/3654502c98832f0d/start") in calls


def test_starting_warehouse_is_reported_without_queueing_a_query():
    c, calls = conn_with(lambda m, p: Resp(200, {"state": "STARTING", "name": "QA WH"}))
    r = c.test_connection()
    assert not r.ok and "is starting" in r.message and all(m == "GET" for m, _ in calls)


def test_running_warehouse_runs_the_probe():
    c, _ = conn_with(lambda m, p: Resp(200, {"state": "RUNNING", "name": "QA WH"}))
    r = c.test_connection()
    assert r.ok and "sp@x" in r.message


def test_no_permission_to_start_says_so():
    c, _ = conn_with(lambda m, p: Resp(200, {"state": "STOPPED", "name": "QA WH"}) if m == "GET" else Resp(403))
    r = c.test_connection()
    assert not r.ok and "not allowed to start" in r.message


def test_unknown_warehouse_and_forbidden_status():
    c, _ = conn_with(lambda m, p: Resp(404))
    assert "not found" in c.test_connection().message
    c, _ = conn_with(lambda m, p: Resp(403))                 # cannot read status: still try the query
    assert c.test_connection().ok


def test_run_stops_early_when_warehouse_is_not_ready(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app, svc
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]

    class FakeDbx:
        def wait_until_ready(self, max_wait=150):
            return False, "SQL warehouse 'QA WH' is starting (waited 150 s)"
    monkeypatch.setattr(svc, "connector", lambda env, side: FakeDbx() if side == "data" else (_ for _ in ()).throw(RuntimeError("no bi")))
    t0 = time.time()
    out = svc.run(pid, "tester")
    assert time.time() - t0 < 10
    res = svc.store.results(out["run_id"]) if hasattr(svc.store, "results") else []
    assert out["summary"]


def test_run_waits_for_a_starting_warehouse(monkeypatch):
    states = iter(["STOPPED", "STARTING", "STARTING", "RUNNING"])
    current = {"s": "STOPPED"}

    def api(m, p):
        if m == "POST":
            return Resp(200)
        current["s"] = next(states, "RUNNING")
        return Resp(200, {"state": current["s"], "name": "QA WH"})
    c, calls = conn_with(api)
    ready, why = c.wait_until_ready(max_wait=5, poll=0.01)
    assert ready and ("POST", "/api/2.0/sql/warehouses/3654502c98832f0d/start") in calls


def test_wait_gives_up_with_reason(monkeypatch):
    c, _ = conn_with(lambda m, p: Resp(200, {"state": "STARTING", "name": "QA WH"}))
    ready, why = c.wait_until_ready(max_wait=0.05, poll=0.01)
    assert not ready and "is starting" in why and "waited" in why


def test_not_validated_explains_the_dax():
    from app.engine.runner import _resolve_kpi, Blocked, ExecContext
    from app.core.models import KPIDefinition, TestCase, BIBinding
    from app.main import svc
    from fastapi.testclient import TestClient
    from app.main import app
    pid = TestClient(app).post("/api/projects/sample").json()["id"]
    k = KPIDefinition(id="K1", name="Rate", business_definition="", kind="simple", basis="inferred", approval_status="DRAFT",
                      bi=BIBinding(measure="Rate"), translation_notes=["Not auto-translatable: uses LASTDATE time intelligence. Provide a definition"])
    ctx = ExecContext(env=svc.env(pid), bi=None, data=object(), kpis={"K1": k}, model=None, analyses={})
    t = TestCase(id="T", name="x", category="KPI", business_objective="", environment_id=pid, kpi_id="K1", executor="kpi_value")
    with pytest.raises(Blocked) as e:
        _resolve_kpi(ctx, t)
    assert "uses LASTDATE time intelligence" in str(e.value) and "business definition" in str(e.value)
