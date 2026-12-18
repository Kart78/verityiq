"""Databricks SQL warehouse adapter (Unity Catalog).

Requires `pip install databricks-sql-connector`. Uses named parameters (:p0 ...) supported
by databricks-sql-connector >= 3.0. Every statement passes the read-only guard first.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Optional

from ..core.models import ColumnMeta, RunMode, SourceTableMeta
from ..engine.sql_safety import assert_read_only
from .base import Capability, ConnectionTestResult, ConnectorError, DataConnector, QueryResult


class WarehouseStarting(Exception):
    def __init__(self, signed_in: bool, wait: float):
        super().__init__("warehouse did not answer in time")
        self.signed_in, self.wait = signed_in, wait


class DatabricksConnector(DataConnector):
    platform = "databricks"
    sql_dialect = "databricks"
    mode = RunMode.LIVE

    def __init__(self, config: dict, connect_fn=None):
        super().__init__(config)
        self._connect_fn = connect_fn

    def capabilities(self) -> set[str]:
        return {Capability.LIST_SCHEMAS, Capability.LIST_TABLES, Capability.DESCRIBE_TABLE,
                Capability.EXECUTE_SQL, Capability.TABLE_STATS}

    # ------------------------------------------------------------ authentication
    AZURE_DATABRICKS_SCOPE = "2ff814a6-3304-4ab8-85cb-cd0e6f879c1d/.default"   # fixed Azure Databricks resource id

    def _host(self) -> str:
        return re.sub(r"^https?://", "", str(self.config["server_hostname"]).strip()).split("/")[0]

    def auth_mode(self) -> str:
        if self.config.get("client_id") and self.config.get("client_secret"):
            return "entra-sp" if self.config.get("tenant_id") else "databricks-sp"
        return "pat" if self.config.get("access_token") else "none"

    def _token(self) -> str:
        """Access token for the SQL warehouse. Service principals are exchanged automatically and refreshed."""
        mode = self.auth_mode()
        if mode == "pat":
            return str(self.config["access_token"]).strip()
        if mode == "none":
            has_id, has_secret = bool(self.config.get("client_id")), bool(self.config.get("client_secret"))
            if has_secret and not has_id:
                raise ConnectorError("Client (application) ID is missing - a client secret is saved, but Databricks also needs "
                                     "the service principal's application ID. Enter it in Settings and save.")
            if has_id and not has_secret:
                raise ConnectorError("Client secret is missing - enter the service principal's secret in Settings and save.")
            raise ConnectorError("No credentials: enter a client ID + client secret (service principal) or an access token in Settings")
        if getattr(self, "_tok", None) and time.time() < self._tok_exp - 120:
            return self._tok
        import requests
        cid, sec = str(self.config["client_id"]).strip(), str(self.config["client_secret"]).strip()
        if mode == "databricks-sp":
            r = requests.post(f"https://{self._host()}/oidc/v1/token", auth=(cid, sec),
                              data={"grant_type": "client_credentials", "scope": "all-apis"}, timeout=30)
            where = "Databricks OAuth (workspace-managed secret)"
        else:
            r = requests.post(f"https://login.microsoftonline.com/{str(self.config['tenant_id']).strip()}/oauth2/v2.0/token",
                              data={"grant_type": "client_credentials", "client_id": cid, "client_secret": sec,
                                    "scope": self.AZURE_DATABRICKS_SCOPE}, timeout=30)
            where = "Microsoft Entra ID (Azure-managed secret)"
        if r.status_code != 200:
            detail = r.text[:300]
            try:
                j = r.json()
                detail = j.get("error_description") or j.get("error") or detail
            except ValueError:
                pass
            other = ("If the secret was created in Azure (Entra ID), also fill Tenant ID." if mode == "databricks-sp"
                     else "If the secret was created inside Databricks (starts with 'dose'), clear Tenant ID.")
            raise ConnectorError(f"Service principal login failed via {where} ({r.status_code}): {detail}. {other}")
        body = r.json()
        self._tok, self._tok_exp = body["access_token"], time.time() + int(body.get("expires_in", 3600))
        return self._tok

    def _connect(self):
        if self._connect_fn:
            return self._connect_fn()
        try:
            from databricks import sql as dbsql  # type: ignore
        except ImportError as e:
            raise ConnectorError("databricks-sql-connector is not installed: run  .\\.venv\\Scripts\\python.exe -m pip install "
                                 "databricks-sql-connector  and restart the app") from e
        try:                       # corporate TLS inspection: trust the Windows/macOS certificate store if available
            import truststore  # type: ignore
            truststore.inject_into_ssl()
        except Exception:  # noqa: BLE001
            pass
        kwargs = dict(server_hostname=self._host(), http_path=str(self.config["http_path"]).strip(),
                      access_token=self._token(), _socket_timeout=300)
        if self.config.get("catalog"):
            kwargs["catalog"] = self.config["catalog"]   # two-part names (schema.table) resolve in this catalog
        return dbsql.connect(**kwargs)

    def _run(self, sql: str, params: Optional[dict[str, Any]] = None) -> tuple[list[dict], int]:
        t0 = time.time()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, params or None)
            cols = [d[0] for d in cur.description or []]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        return rows, int((time.time() - t0) * 1000)

    # ------------------------------------------------------------ SQL warehouse state (REST API, same credentials)
    def warehouse_id(self) -> Optional[str]:
        m = re.search(r"/(?:warehouses|endpoints)/([0-9a-fA-F]+)", str(self.config.get("http_path") or ""))
        return m.group(1) if m else None

    def _api(self, method: str, path: str, timeout: float = 15):
        import requests
        return requests.request(method, f"https://{self._host()}{path}", timeout=timeout,
                                headers={"Authorization": f"Bearer {self._token()}"})

    def warehouse_status(self) -> dict:
        """{'state': RUNNING|STARTING|STOPPED|STOPPING|DELETED|..., 'name', 'size', ...} or {'error': reason}."""
        wid = self.warehouse_id()
        if not wid:
            return {"error": "the HTTP path does not name a SQL warehouse (/sql/1.0/warehouses/<id>)"}
        try:
            r = self._api("GET", f"/api/2.0/sql/warehouses/{wid}")
        except ConnectorError:
            raise
        except Exception as e:  # noqa: BLE001
            return {"error": f"warehouse status unavailable ({type(e).__name__})"}
        if r.status_code == 404:
            return {"error": f"SQL warehouse {wid} not found - check the HTTP path", "missing": True}
        if r.status_code in (401, 403):
            return {"error": "the service principal may not view this warehouse - grant it CAN USE on the SQL warehouse",
                    "forbidden": True}
        if r.status_code != 200:
            return {"error": f"warehouse status unavailable (HTTP {r.status_code})"}
        j = r.json()
        health = j.get("health") or {}
        return {"id": wid, "state": j.get("state"), "name": j.get("name") or wid, "size": j.get("cluster_size"),
                "serverless": bool(j.get("enable_serverless_compute")), "auto_stop_mins": j.get("auto_stop_mins"),
                "clusters": j.get("num_clusters"), "health": health.get("status"),
                "health_summary": health.get("summary") or (health.get("failure_reason") or {}).get("code")}

    def start_warehouse(self) -> tuple[bool, str]:
        wid = self.warehouse_id()
        try:
            r = self._api("POST", f"/api/2.0/sql/warehouses/{wid}/start")
        except Exception as e:  # noqa: BLE001
            return False, f"could not start it ({type(e).__name__})"
        if r.status_code == 200:
            return True, "start requested"
        if r.status_code in (401, 403):
            return False, "the service principal is not allowed to start it (needs CAN USE / CAN MONITOR on the warehouse)"
        return False, f"start request failed (HTTP {r.status_code}): {r.text[:150]}"

    def wait_until_ready(self, max_wait: float = 180, poll: float = 10) -> tuple[bool, str]:
        """For a test run: start a stopped warehouse and wait for it (up to max_wait s) instead of blocking every test."""
        ready, why = self.warehouse_ready(start=True)
        deadline = time.time() + max_wait
        while not ready and time.time() < deadline:
            time.sleep(poll)
            state = self.warehouse_status().get("state")
            if state == "RUNNING":
                return True, ""
            if state not in ("STARTING", "STOPPED", "STOPPING"):
                ready, why = self.warehouse_ready(start=False)    # not something waiting will fix: report it
                break
        if not ready and "starting" in why:
            why += f" (waited {int(max_wait)} s)"
        return ready, why

    def warehouse_ready(self, start: bool = True) -> tuple[bool, str]:
        """Is the warehouse able to run a query now? Starts a stopped warehouse. Returns (ready, message for the user)."""
        st = self.warehouse_status()
        if "error" in st:
            return (not st.get("missing")), ("" if not st.get("missing") else st["error"])   # unknown: let the query decide
        name, state = st["name"], st.get("state")
        kind = "serverless" if st.get("serverless") else "classic"
        if state == "RUNNING":
            if st.get("health") in ("FAILED", "DEGRADED"):
                return True, f"warehouse '{name}' is running but reports {st['health']}: {st.get('health_summary') or ''}"
            return True, ""
        if state in ("STOPPED", "STOPPING") and start:
            ok, why = self.start_warehouse()
            eta = "about 10 seconds" if st.get("serverless") else "typically 3-5 minutes"
            if ok:
                return False, (f"SQL warehouse '{name}' ({kind}, {st.get('size') or 'size n/a'}) was stopped - VerityIQ asked "
                               f"Databricks to start it; starting takes {eta}. Click Test connections again then.")
            return False, f"SQL warehouse '{name}' is stopped and {why}. Start it in Databricks (SQL Warehouses) and retry."
        if state == "STARTING":
            eta = "about 10 seconds" if st.get("serverless") else "a few minutes for a classic warehouse"
            return False, f"SQL warehouse '{name}' ({kind}) is starting - this takes {eta}. Click Test connections again shortly."
        return False, f"SQL warehouse '{name}' is {state or 'in an unknown state'} - it cannot run queries now."

    TEST_WAIT = 90          # seconds to wait for the probe query; a stopped SQL warehouse can take minutes to start

    def _probe(self, wait: float) -> tuple[list[dict], int]:
        """Run the probe query, but give up after `wait` seconds instead of hanging the request (a hosted request is
        cut off by the platform, leaving no message at all). Raises WarehouseStarting when signed in but no answer."""
        import threading
        state: dict = {}

        def work():
            t0 = time.time()
            try:
                with self._connect() as conn:
                    state["signed_in"] = True
                    with conn.cursor() as cur:
                        state["cursor"] = cur
                        cur.execute("SELECT current_catalog() AS catalog, current_user() AS usr")
                        cols = [d[0] for d in cur.description or []]
                        state["rows"] = [dict(zip(cols, r)) for r in cur.fetchall()]
                state["ms"] = int((time.time() - t0) * 1000)
            except Exception as e:  # noqa: BLE001
                state["error"] = e

        th = threading.Thread(target=work, daemon=True)
        th.start()
        th.join(wait)
        if th.is_alive():
            try:
                if state.get("cursor") is not None:
                    state["cursor"].cancel()            # do not leave the query queued on the warehouse
            except Exception:  # noqa: BLE001
                pass
            raise WarehouseStarting(bool(state.get("signed_in")), wait)
        if "error" in state:
            raise state["error"]
        return state["rows"], state["ms"]

    def test_connection(self) -> ConnectionTestResult:
        try:
            ready, why = self.warehouse_ready(start=True)
            if not ready:
                return ConnectionTestResult(False, f"Signed in as the service principal. {why}", RunMode.LIVE)
            rows, ms = self._probe(float(self.config.get("test_wait") or self.TEST_WAIT))
            return ConnectionTestResult(True, f"Connected as {rows[0]['usr']} via {self.auth_mode()} "
                                              f"(catalog {rows[0]['catalog']}, {ms} ms)", RunMode.LIVE)
        except WarehouseStarting as w:
            if w.signed_in:
                st = self.warehouse_status() if self.warehouse_id() else {}
                state = st.get("state")
                detail = (f"The warehouse reports {state}" + (f" ({st.get('health')}: {st.get('health_summary')})"
                                                               if st.get("health") not in (None, "HEALTHY") else "") + ". "
                          if state else "")
                cause = ("It is running, so the query is waiting in its queue: the warehouse may be busy (raise its maximum "
                         "clusters) or the service principal may lack USE CATALOG / SELECT on the tables. "
                         if state == "RUNNING" else
                         "It is most likely still starting (a stopped classic warehouse can take several minutes). ")
                return ConnectionTestResult(False, f"Signed in to Databricks as the service principal, but the SQL warehouse "
                                                   f"did not answer within {int(w.wait)} s. {detail}{cause}"
                                                   f"Click Test connections again in a minute.", RunMode.LIVE)
            return ConnectionTestResult(False, f"No answer from {self._host()} within {int(w.wait)} s - check the server "
                                               f"hostname, and that the workspace accepts connections from this app "
                                               f"(IP access lists / private link).", RunMode.LIVE)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            hint = ("client ID or secret rejected" if "Service principal login failed" in msg else
                    "token invalid/expired" if re.search(r"401|403|invalid access token|Unauthorized", msg, re.I) else
                    "table/catalog not found - set Default catalog" if "TABLE_OR_VIEW_NOT_FOUND" in msg else
                    "HTTP path / warehouse not found" if re.search(r"404|RESOURCE_DOES_NOT_EXIST", msg, re.I) else
                    "TLS certificate not trusted - pip install truststore" if re.search(r"SSL|CERTIFICATE", msg, re.I) else
                    "timed out - warehouse starting or proxy blocking" if re.search(r"timed out|timeout", msg, re.I) else "")
            local_tip = "" if os.environ.get("VERCEL") else "  (run scripts\\check_databricks.py for a step-by-step diagnosis)"
            return ConnectionTestResult(False, (hint + " | " if hint else "") + msg[:300] + local_tip, RunMode.LIVE)

    def list_tables(self, catalog=None, schema=None) -> list[SourceTableMeta]:
        catalog = catalog or self.config.get("catalog")
        where, params = [], {}
        if schema:
            where.append("table_schema = :schema")
            params["schema"] = schema
        sql = (f"SELECT table_catalog, table_schema, table_name, table_type FROM {catalog}.information_schema.tables"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY 2, 3 LIMIT 2000")
        rows, _ = self._run(sql, params)
        return [SourceTableMeta(catalog=r["table_catalog"], schema_name=r["table_schema"], name=r["table_name"],
                                table_type=r["table_type"]) for r in rows]

    def describe_table(self, fqn: str) -> SourceTableMeta:
        """Column names and physical types for a 1-, 2- or 3-part name (resolved like the queries)."""
        from ..core.environment import quote_fqn
        rows, _ = self._run(f"DESCRIBE TABLE {quote_fqn(fqn)}")
        cols = []
        for r in rows:
            name = r.get("col_name") or ""
            if not name or name.startswith("#"):
                break                                   # partition / detail sections follow
            cols.append(ColumnMeta(name=name, data_type=r.get("data_type")))
        parts = fqn.split(".")
        return SourceTableMeta(catalog=parts[0] if len(parts) == 3 else None, schema_name=parts[-2] if len(parts) > 1 else None,
                               name=parts[-1], columns=cols)

    def find_tables(self, names: list[str]) -> dict[str, list[str]]:
        """Where do these tables/views really live? Unity Catalog lists every object this identity can see
        (system.information_schema.tables). -> {lower name: ["catalog.schema.table", ...]}: exact names first,
        then names that contain it (e.g. vw_<name>, <name>_v)."""
        want = sorted({str(n).strip("`").lower() for n in names if n and re.fullmatch(r"[\w$ -]{1,128}", str(n).strip("`"))})[:100]
        if not want:
            return {}
        lit = lambda x: "'" + x.replace("\\", "\\\\").replace("'", "''") + "'"
        out: dict[str, list[str]] = {n: [] for n in want}
        rows, _ = self._run("SELECT table_catalog, table_schema, table_name FROM system.information_schema.tables "
                            f"WHERE lower(table_name) IN ({', '.join(lit(n) for n in want)}) "
                            "AND table_schema <> 'information_schema' LIMIT 1000")
        for r in rows:
            out.setdefault(str(r["table_name"]).lower(), []).append(f"{r['table_catalog']}.{r['table_schema']}.{r['table_name']}")
        missing = [n for n in want if not out.get(n)][:20]
        if missing:
            cond = " OR ".join(f"lower(table_name) LIKE {lit('%' + n.replace('_', chr(92) + '_') + '%')}" for n in missing)
            rows, _ = self._run("SELECT table_catalog, table_schema, table_name FROM system.information_schema.tables "
                                f"WHERE ({cond}) AND table_schema <> 'information_schema' LIMIT 200")
            for r in rows:
                for n in missing:
                    if n in str(r["table_name"]).lower():
                        out[n].append(f"{r['table_catalog']}.{r['table_schema']}.{r['table_name']}")
        return {k: sorted(set(v)) for k, v in out.items()}

    def sample_values(self, fqn: str, column: str, n: int = 200) -> list:
        from ..core.environment import quote_fqn, quote_ident
        rows, _ = self._run(f"SELECT DISTINCT {quote_ident(column)} AS v FROM {quote_fqn(fqn)} "
                            f"WHERE {quote_ident(column)} IS NOT NULL LIMIT {int(n)}")
        return [r["v"] for r in rows]

    def execute_sql(self, sql: str, params=None) -> QueryResult:
        assert_read_only(sql, self.sql_dialect)
        body = "\n".join(l for l in sql.splitlines() if not l.lstrip().startswith("--")).strip()   # comments are for people
        rows, ms = self._run(body, params)
        return QueryResult(rows=rows, query_text=sql, language="sql", connector=self.platform, mode=RunMode.LIVE,
                           elapsed_ms=ms, extra={"params": params or {}})
