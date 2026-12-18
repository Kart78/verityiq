"""Latest-snapshot measures (col = MAX(col) via VAR, LASTDATE) translate to SQL and compute the right value."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import duckdb
import pytest

COLS = [("customer_id", "string"), ("pii_flag", "string"), ("record_date", "dateTime"), ("pii_ids", "int64"), ("total_ids", "int64")]
T = "RPT_Acxiom_Enrichment"


def tmdl(measures, table=T):
    s = f"table '{table}'\n"
    for m, e in measures:
        s += f"\tmeasure '{m}' = {e}\n\t\tlineageTag: {abs(hash(m))}\n\n"
    for col, dt in COLS:
        s += f"\tcolumn {col}\n\t\tdataType: {dt}\n\t\tsourceColumn: {col}\n\n"
    s += (f"\tpartition '{table}' = m\n\t\tmode: import\n\t\tsource =\n\t\t\t\tlet\n"
          '\t\t\t\t    Source = Databricks.Catalogs("h", "/sql/1.0/warehouses/1", [Catalog=null]),\n'
          '\t\t\t\t    c = Source{[Name="cat",Kind="Database"]}[Data],\n'
          '\t\t\t\t    s = c{[Name="sch",Kind="Schema"]}[Data],\n'
          f'\t\t\t\t    t = s{{[Name="{table.lower()}",Kind="Table"]}}[Data]\n\t\t\t\tin\n\t\t\t\t    t\n')
    return s


def project(measures, name):
    from app.main import svc
    files = [("P/P.SemanticModel/definition.pbism", b'{"version":"4.0"}'),
             ("P/P.SemanticModel/definition/model.tmdl", b"model Model\n\tculture: en-US\n"),
             (f"P/P.SemanticModel/definition/tables/{T}.tmdl", tmdl(measures).encode())]
    pid = svc.create_project_from_files(files, "t", name=name)["id"]
    return svc, pid


def run_sql(sql, params):
    from app.engine.dialects import to_dialect
    con = duckdb.connect()
    con.execute("ATTACH ':memory:' AS cat; CREATE SCHEMA cat.sch")
    con.execute("CREATE TABLE cat.sch.rpt_acxiom_enrichment (customer_id VARCHAR, pii_flag VARCHAR, record_date DATE, pii_ids INT, total_ids INT)")
    con.execute("""INSERT INTO cat.sch.rpt_acxiom_enrichment VALUES
        ('a','Y','2026-12-01',5,10), ('b','N','2026-12-01',1,10),
        ('a','Y','2026-12-02',7,20), ('b','Y','2026-12-02',3,20), ('c','N','2026-12-02',0,20),
        ('a','N','2026-12-03',0,30), ('d','N','2026-12-03',0,30), ('e','Y','2026-12-03',1,30)""")
    return con.execute(to_dialect(sql, "duckdb", params)).fetchone()[0]


VARIANTS = {
    "var max": [("BM_PII", f"VAR _d = MAX({T}[record_date]) RETURN CALCULATE(DISTINCTCOUNT({T}[customer_id]), {T}[pii_flag] = \"Y\", {T}[record_date] = _d)"),
                ("BM_Total", f"VAR _d = MAX({T}[record_date]) RETURN CALCULATE(DISTINCTCOUNT({T}[customer_id]), {T}[record_date] = _d)")],
    "filter max": [("BM_PII", f"CALCULATE(DISTINCTCOUNT({T}[customer_id]), {T}[pii_flag] = \"Y\", FILTER({T}, {T}[record_date] = MAX({T}[record_date])))"),
                   ("BM_Total", f"CALCULATE(DISTINCTCOUNT({T}[customer_id]), FILTER({T}, {T}[record_date] = MAX({T}[record_date])))")],
    "lastdate": [("BM_PII", f"CALCULATE(DISTINCTCOUNT({T}[customer_id]), {T}[pii_flag] = \"Y\", LASTDATE({T}[record_date]))"),
                 ("BM_Total", f"CALCULATE(DISTINCTCOUNT({T}[customer_id]), LASTDATE({T}[record_date]))")],
}


@pytest.mark.parametrize("label", list(VARIANTS))
def test_latest_snapshot_ratio(label):
    from app.engine.sql_generator import kpi_value_sql
    svc, pid = project(VARIANTS[label] + [("KPI_Overall Enriched Rate %", "DIVIDE([BM_PII], [BM_Total], 0)")], f"latest {label}")
    k = next(k for k in svc.kpis(pid) if k.name == "KPI_Overall Enriched Rate %")
    assert k.kind == "ratio", k.translation_notes
    assert any(f.op == "latest" for f in k.numerator.filters + k.denominator.filters)
    g = kpi_value_sql(k, svc.env(pid), [], allow_draft=True)
    assert "MAX(" in g.sql
    # latest date overall is 2026-12-03 (the PII filter does not move it): PII customers e (1) / a,d,e (3)
    assert abs(run_sql(g.sql, g.params) - 1 / 3) < 1e-9


def test_calendar_lastdate_is_not_translated():
    from app.analyzers.dax_infer import _is_calendar
    assert _is_calendar("Dim_Date") and _is_calendar("Calendar") and _is_calendar("Date")
    assert not _is_calendar("RPT_Acxiom_Enrichment") and not _is_calendar("RPT_Data Freshness")


def test_latest_respects_report_filters():
    """A slicer/page filter does narrow the latest date, exactly as in the report."""
    from app.core.models import FilterSpec
    from app.engine.sql_generator import kpi_value_sql
    svc, pid = project(VARIANTS["var max"] + [("KPI_Overall Enriched Rate %", "DIVIDE([BM_PII], [BM_Total], 0)")], "latest ctx")
    k = next(k for k in svc.kpis(pid) if k.name == "KPI_Overall Enriched Rate %")
    ctx = [FilterSpec(field=f"{T}.record_date", op="<=", value="2026-12-02")]
    g = kpi_value_sql(k, svc.env(pid), ctx, allow_draft=True)
    assert abs(run_sql(g.sql, g.params) - 2 / 3) < 1e-9      # latest within the filter is 12-02: a,b / a,b,c
