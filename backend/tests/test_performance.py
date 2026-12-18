"""Performance tab: Performance analyzer export, VertiPaq view, DAX query guard."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app.analyzers.performance import is_read_only_dax, parse_performance_analyzer, vertipaq_view

PA = Path(__file__).with_name("data_perf_analyzer.json").read_bytes()


def test_parse_matches_the_pane_breakdown():
    p = parse_performance_analyzer(PA)
    assert len(p["visuals"]) == 8 and p["actions"] == 1
    top = p["visuals"][0]                                     # slowest first
    assert top["total_ms"] == top["dax_ms"] + top["render_ms"] + top["other_ms"]
    assert top["dax_ms"] == 2400 and top["render_ms"] == 150 and top["rows"] == 12
    assert "EVALUATE" in top["query"]


def test_findings_and_measures_via_api():
    from app.main import app
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    r = c.post(f"/api/environments/{pid}/performance/analyzer", files={"file": ("perf.json", PA)})
    assert r.status_code == 200, r.text
    a = r.json()["analyzer"]
    by = {v["title"]: v for v in a["visuals"]}
    slow = [v for v in a["visuals"] if any("Slow DAX query" in f["text"] for f in v["findings"])]
    assert len(slow) == 2 and all(v["measures"] for v in slow)
    assert any("Returns 40,000 rows" in f["text"] for v in a["visuals"] for f in v["findings"])
    assert any("Waited" in f["text"] for v in a["visuals"] for f in v["findings"])
    assert all(v["page"] for v in a["visuals"])              # matched to report pages
    assert a["summary"]["visuals"] == 8 and a["summary"]["slow"] >= 4
    assert r.json()["dax_query"]["available"] is False       # no Power BI dataset configured on the sample
    assert c.delete(f"/api/environments/{pid}/performance/analyzer").json()["analyzer"] is None


def test_bad_file_is_refused():
    from app.main import app
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    r = c.post(f"/api/environments/{pid}/performance/analyzer", files={"file": ("x.json", b'{"nope": 1}')})
    assert r.status_code == 400 and "No events" in r.json()["detail"]


def test_vertipaq_hints():
    stats = {"total_bytes": 1000, "tables": {"sales": {"table": "Sales", "bytes": 900, "rows": 10}},
             "columns": {"sales|ts": {"table": "Sales", "column": "TS", "bytes": 600, "cardinality": 90000, "data_type": "DateTime"},
                         "sales|note": {"table": "Sales", "column": "Note", "bytes": 300, "cardinality": 10, "data_type": "String"}}}
    v = vertipaq_view(stats, [{"type": "column", "status": "unused", "table": "Sales", "name": "Note"}])
    cols = {c["column"]: c for c in v["columns"]}
    assert "date-time" in cols["TS"]["hints"][0] and cols["TS"]["share"] == 60.0
    assert any("unused" in h for h in cols["Note"]["hints"]) and v["unused_bytes"] == 300


@pytest.mark.parametrize("q,ok", [("EVALUATE ROW(\"x\", 1)", True), ("// c\nDEFINE MEASURE T[m] = 1 EVALUATE ROW(\"m\", [m])", True),
                                  ("DROP TABLE x", False), ("", False), ("SELECT 1", False)])
def test_only_dax_queries(q, ok):
    assert is_read_only_dax(q) is ok


def test_query_endpoint_explains_missing_dataset():
    from app.main import app
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    r = c.post(f"/api/environments/{pid}/performance/query", json={"query": "DROP x"})
    assert r.status_code == 400 and "EVALUATE" in r.json()["detail"]


def test_query_runs_with_timings(monkeypatch):
    from app.main import app, svc
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    calls = []

    class FakeBI:
        def run_dax(self, q):
            calls.append(q)
            return {"columns": ["[x]"], "rows": [{"[x]": 1}], "row_count": 1, "ms": 120 - 40 * len(calls), "truncated": False}
    monkeypatch.setattr(svc, "connector", lambda env, side: FakeBI())
    r = c.post(f"/api/environments/{pid}/performance/query", json={"query": "EVALUATE ROW(\"x\", 1)", "runs": 3})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["timings_ms"] == [80, 40, 0] and j["first_ms"] == 80 and j["best_ms"] == 0 and len(calls) == 3
