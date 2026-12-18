"""Data freshness tests: only on a real load/refresh timestamp, never a guessed business date."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient


def setup():
    from app.main import app, svc
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    return c, svc, pid


def fresh(c, pid):
    c.post(f"/api/environments/{pid}/tests/generate")
    return {t["id"]: t for t in c.get(f"/api/environments/{pid}/tests").json() if t["id"].startswith("DQ.FRESH")}


def test_business_date_alone_is_never_used():
    from app.core.environment import save_project_environment
    c, svc, pid = setup()
    env = svc.env(pid)
    del env.mapping.fields["Cases.UpdatedAt"]               # only created_date (a business date) is left
    save_project_environment(env); svc.reload()
    assert "DQ.FRESH.Cases" not in fresh(c, pid)


def test_load_timestamp_is_used():
    c, svc, pid = setup()
    t = fresh(c, pid)["DQ.FRESH.Cases"]
    assert "updated_at" in t["name"]


def test_user_choice_and_none():
    c, svc, pid = setup()
    r = c.patch(f"/api/environments/{pid}/settings", json={"freshness_columns": {"Cases": "created_date"}})
    assert r.status_code == 200
    assert "created_date" in fresh(c, pid)["DQ.FRESH.Cases"]["name"]
    c.patch(f"/api/environments/{pid}/settings", json={"freshness_columns": {"Cases": ""}})
    assert "DQ.FRESH.Cases" not in fresh(c, pid)
    c.patch(f"/api/environments/{pid}/settings", json={"freshness_columns": {"Cases": "auto"}})
    assert "DQ.FRESH.Cases" in fresh(c, pid)


def test_column_missing_in_source_is_skipped():
    c, svc, pid = setup()
    svc.store.save_snapshot(pid, "source_types", {"checks": [], "columns": {"Cases": ["case_id", "created_date"]}})
    assert "DQ.FRESH.Cases" not in fresh(c, pid)              # updated_at is not in the real table


def test_report_freshness_table_is_used():
    from app.core.environment import FieldMapping, TableMapping, save_project_environment
    c, svc, pid = setup()
    env = svc.env(pid)
    env.mapping.tables["RPT_Data Freshness"] = TableMapping(source="main.cc.data_freshness")
    env.mapping.fields["RPT_Data Freshness.LastRun"] = FieldMapping(table="RPT_Data Freshness", source="last_run_date", data_type="date")
    save_project_environment(env); svc.reload()
    c.post(f"/api/environments/{pid}/scope", json={"mode": "all", "include": {"data_quality": True}})
    t = fresh(c, pid)
    assert "DQ.FRESH.RPT_Data Freshness" in t


def test_summary_lists_date_columns_and_choice():
    c, svc, pid = setup()
    svc.store.save_snapshot(pid, "source_types", {"checks": [{"table": "Cases", "status": "found", "columns_found": 1, "columns_total": 1}],
                                                  "columns": {"Cases": ["created_date", "updated_at"]}})
    chk = c.get(f"/api/projects/{pid}").json()["source_check"]["checks"][0]
    assert chk["date_columns"] == ["created_date", "updated_at"] and chk["freshness_column"] is None
