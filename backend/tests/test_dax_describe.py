"""Plain-language DAX summaries and the DAX Analysis payload."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app.analyzers.dax_describe import describe_dax as D


@pytest.mark.parametrize("dax,expected", [
    ("SUM(Sales[Amount])", "sum of Sales.Amount"),
    ("COUNTROWS('Report views')", "count of Report views rows"),
    ("CALCULATE([Margin], SAMEPERIODLASTYEAR('Calendar'[Date]))", "[Margin] for the same period last year"),
    ("CALCULATE([Sales], 'Product'[Color] = \"Red\", DATESYTD('Calendar'[Date]))", "[Sales] year to date, where Product.Color = 'Red'"),
    ("CALCULATE([Total], REMOVEFILTERS('calendar'[Date2Key]))", "[Total] ignoring filters on calendar.Date2Key"),
    ("DIVIDE(SUM(S[A]), SUM(S[B]))", "(sum of S.A) ÷ (sum of S.B)"),
    ("VAR p = CALCULATE([X], PREVIOUSMONTH('d'[D])) RETURN DIVIDE([X] - p, p)",
     "([X] − ([X] for the previous month)) ÷ ([X] for the previous month)"),
    ("IF(ISBLANK([A]), BLANK(), [A] * 2)", "if [A] is blank then blank, otherwise [A] × 2"),
    ("SELECTEDVALUE(capacities[displayName])", "the selected capacities.displayName"),
    ("// note\nSUMX(Sales, Sales[Qty] * Sales[Price])", "sum over Sales of Sales.Qty × Sales.Price"),
    ("TOTALYTD(SUM(Sales[Amount]), 'Date'[Date])", "sum of Sales.Amount year to date"),
])
def test_describe(dax, expected):
    assert D(dax) == expected


def test_describe_never_raises():
    for junk in ["", "(((", "VAR", "RETURN", "[", "'", "\"unterminated", "IF(", "a b c d"]:
        assert isinstance(D(junk), str)


def test_dax_analysis_payload():
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    c.post(f"/api/environments/{pid}/tests/generate")
    d = c.get(f"/api/environments/{pid}/dax-analysis").json()
    assert d["available"]
    assert all(not k["measure"].startswith("implicit:") for k in d["kpis_without_measure"])
    for m in d["measures"]:
        assert m["dax_logic"] and not m["dax_logic"].startswith("Not auto")
        assert all(not __import__("re").fullmatch(r"[0-9a-f]{16,}", v) for v in m["visuals"])   # readable names, not ids
