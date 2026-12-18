"""Source tables not found under the model's name are located in the catalog (Unity Catalog information_schema)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.core.models import ColumnMeta, SourceTableMeta


class FakeDbx:
    """Only fully qualified names that exist in `real` can be described."""
    def __init__(self, real, catalog_index):
        self.real, self.index, self.lookups = real, catalog_index, []

    def describe_table(self, fq):
        if fq not in self.real:
            raise RuntimeError(f"[TABLE_OR_VIEW_NOT_FOUND] The table or view `{fq}` cannot be found.")
        return SourceTableMeta(name=fq.split(".")[-1], columns=[ColumnMeta(name=c, data_type="string") for c in self.real[fq]])

    def find_tables(self, names):
        self.lookups.append(sorted(names))
        return {n.lower(): self.index.get(n.lower(), []) for n in names}

    def sample_values(self, fq, col, n=200):
        return []


def setup(monkeypatch, real, index):
    from app.main import app, svc
    from app.core.environment import save_project_environment
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    env = svc.env(pid)
    env.mapping.tables["Cases"].source = "customer_cdw_ing.cases"          # two-part name, like the report
    env.mapping.tables["Customers"].source = "customer_cdw_ing.customers"
    save_project_environment(env); svc.reload()
    fake = FakeDbx(real, index)
    monkeypatch.setattr(svc, "connector", lambda e, side: fake)
    return svc, pid, fake


def test_single_match_is_fixed_and_rechecked(monkeypatch):
    cols = ["case_id", "customer_id", "status", "created_date", "updated_at", "channel", "handle_time_min", "csat", "fcr", "escalated", "state", "agent_name"]
    real = {"tmna_qa.customer_cdw_ing.cases": cols}
    svc, pid, fake = setup(monkeypatch, real, {"cases": ["tmna_qa.customer_cdw_ing.cases"],
                                               "customers": ["tmna_qa.customer_cdw_ing.customers", "tmna_dev.customer_cdw_ing.customers"]})
    rep = svc.refresh_source_types(pid)
    assert rep["auto_fixed"] == ["Cases: customer_cdw_ing.cases -> tmna_qa.customer_cdw_ing.cases"]
    assert svc.env(pid).mapping.tables["Cases"].source == "tmna_qa.customer_cdw_ing.cases"
    chk = {c["table"]: c for c in rep["checks"]}
    assert chk["Cases"]["status"] == "found"
    assert chk["Customers"]["status"] == "not_found"                       # two catalogs hold it: user chooses
    assert chk["Customers"]["candidates"] == ["tmna_dev.customer_cdw_ing.customers", "tmna_qa.customer_cdw_ing.customers"]
    assert "no catalog" in chk["Customers"]["error"]
    assert len(fake.lookups) == 2                                          # one lookup, plus one on the re-check


def test_no_match_leaves_name_and_says_why(monkeypatch):
    svc, pid, fake = setup(monkeypatch, {}, {})
    rep = svc.refresh_source_types(pid)
    chk = {c["table"]: c for c in rep["checks"]}
    assert chk["Cases"]["status"] == "not_found" and chk["Cases"]["candidates"] == []
    assert svc.env(pid).mapping.tables["Cases"].source == "customer_cdw_ing.cases"
    assert "auto_fixed" not in rep


def test_catalog_given_as_connection_option_and_renames():
    from app.metadata.pbip import parse_expressions, parse_tmdl_table
    exprs = parse_expressions('expression src_RPT =\n\t\tlet\n\t\t    Source = Databricks.Catalogs("h", "/sql/1.0/warehouses/c8", [Catalog="tmna_cdw_qa", Database=null]),\n'
                              '\t\t    sch = Source{[Name="customer_cdw_ing",Kind="Schema"]}[Data],\n'
                              '\t\t    tbl = sch{[Name="rpt_customer_dq_metrics",Kind="View"]}[Data]\n\t\tin\n\t\t    tbl\n\tlineageTag: x\n')
    t = parse_tmdl_table('table RPT_Customer_DQ_Metrics\n\tcolumn RecordDate\n\t\tdataType: dateTime\n\t\tsourceColumn: RecordDate\n'
                         '\tpartition P = m\n\t\tmode: import\n\t\tsource =\n\t\t\t\tlet\n\t\t\t\t    Source = src_RPT,\n'
                         '\t\t\t\t    R = Table.RenameColumns(Source, {{"record_create_dt", "RecordDate"}}),\n'
                         '\t\t\t\t    D = Table.TransformColumns(R, {{"RecordDate", each try Date.From(_) otherwise null, type nullable date}})\n'
                         '\t\t\t\tin\n\t\t\t\t    D\n', "x.tmdl", exprs)
    assert t.source_ref == "tmna_cdw_qa.customer_cdw_ing.rpt_customer_dq_metrics"
    assert t.columns[0].physical_column == "record_create_dt"
