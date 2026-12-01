"""Screenshot scope (browser OCR), scope protection and Databricks credential messages."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

OCR_TEXT = "Customer Service Overview\nTotal Cases Closed Cases FCR % Avg Handle Time (min)\n12,480 11,032 71.4% 8.2\n" \
           "Escalation Rate by Month CSAT Score trend\n"


@pytest.fixture()
def project():
    from app.main import app
    c = TestClient(app)
    pid = c.post("/api/projects/sample").json()["id"]
    return c, pid


def test_browser_ocr_text_is_matched_with_ocr_tolerance(project):
    c, pid = project
    r = c.post(f"/api/environments/{pid}/scope/files", files={"files": ("dash.png.ocr.txt", OCR_TEXT.encode())})
    assert r.status_code == 200, r.text
    sc = r.json()
    assert sc["files"][0]["file"] == "dash.png" and sc["files"][0]["how"] == "OCR (in your browser)"
    picked = sorted(row["measure"] for row in sc["rows"] if row["selected"])
    assert picked == sorted(["Total Cases", "Closed Cases", "FCR %", "Avg Handle Time (min)", "CSAT Score", "Escalation Rate"])


def test_unreadable_document_keeps_scope_and_tests(project):
    c, pid = project
    before = len(c.get(f"/api/environments/{pid}/tests").json())
    scope_before = c.get(f"/api/environments/{pid}/scope").json()["mode"]
    r = c.post(f"/api/environments/{pid}/scope/files", files={"files": ("blank.png.ocr.txt", b"")})
    assert r.status_code == 200
    assert r.json()["mode"] == scope_before
    assert len(c.get(f"/api/environments/{pid}/tests").json()) == before


def test_applying_empty_selection_is_refused(project):
    c, pid = project
    before = len(c.get(f"/api/environments/{pid}/tests").json())
    r = c.post(f"/api/environments/{pid}/scope", json={"mode": "requirements", "selected": []})
    assert r.status_code == 400 and "No KPIs selected" in r.json()["detail"]
    assert len(c.get(f"/api/environments/{pid}/tests").json()) == before


def test_neighbouring_cards_do_not_create_false_matches():
    from app.core.scope import _words_agree
    assert not _words_agree("cases yoy percent", "cases fcr percent")
    assert _words_agree("leads contacted", "leads cortscted")              # OCR typo
    assert _words_agree("executive sales overview", "executivesalesoverview")  # merged words


@pytest.mark.parametrize("cfg,expect", [
    ({"client_secret": "x"}, "Client (application) ID is missing"),
    ({"client_id": "abc"}, "Client secret is missing"),
    ({}, "No credentials"),
])
def test_databricks_says_which_credential_is_missing(cfg, expect):
    from app.connectors.databricks import DatabricksConnector
    conn = DatabricksConnector({"server_hostname": "x.cloud.databricks.com", "http_path": "/sql/1.0/warehouses/1", **cfg})
    with pytest.raises(Exception) as e:
        conn._token()
    assert expect in str(e.value)


def test_session_reports_ocr_mode():
    from app.main import app
    s = TestClient(app).get("/api/session").json()
    assert s["ocr"] in ("server", "browser") and "hosted" in s
