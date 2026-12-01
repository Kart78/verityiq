"""A downloaded KPI definition template must re-import unchanged (no errors, same definitions)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient


def _defs(c, pid):
    out = {}
    for k in c.get(f"/api/environments/{pid}/kpis").json():
        if k.get("basis") == "business":
            out[k["id"]] = (k["business_definition"], k["kind"], k.get("measure"), k.get("numerator"), k.get("denominator"),
                            k.get("multiplier"))
    return out


def test_template_roundtrip_keeps_definitions():
    from app.main import app
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    before = _defs(c, pid)
    assert before, "sample project should carry business definitions"
    assert any(v[1] == "ratio" for v in before.values())
    for fmt, name in (("xlsx", "defs.xlsx"), ("csv", "defs.csv")):
        tpl = c.get(f"/api/environments/{pid}/definitions/template?format={fmt}")
        assert tpl.status_code == 200
        r = c.post(f"/api/environments/{pid}/definitions", files={"file": (name, tpl.content)})
        assert r.status_code == 200, r.text
        assert r.json()["errors"] == [], r.json()["errors"]
        assert _defs(c, pid) == before


def test_template_lists_real_measures_first():
    import io
    import openpyxl
    from app.main import app
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    c.post(f"/api/environments/{pid}/tests/generate")                    # adds implicit (column) KPIs
    wb = openpyxl.load_workbook(io.BytesIO(c.get(f"/api/environments/{pid}/definitions/template?format=xlsx").content))
    measures = [r[2] for r in wb.active.iter_rows(min_row=2, values_only=True) if r[2]]
    implicit = [i for i, m in enumerate(measures) if str(m).startswith("implicit:")]
    real = [i for i, m in enumerate(measures) if not str(m).startswith("implicit:")]
    assert real and (not implicit or max(real) < min(implicit))
