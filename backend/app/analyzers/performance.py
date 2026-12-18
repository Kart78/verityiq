"""Report performance (DAX Studio-style), without a live connection to the model.

* Performance Analyzer: the JSON that Power BI Desktop / the service exports from the Performance analyzer pane.
  Each visual has a "Visual Container Lifecycle" event; its child events (linked by parentId) include
  "Execute DAX Query" (metrics: QueryText, RowCount) and "Render". The pane's columns are reproduced:
  DAX query = Execute DAX Query, Visual display = Render, Other = the rest of the lifecycle (mostly waiting on other
  visuals). Measures used are read from the query text and matched to the model.
* VertiPaq: model, table and column memory from a .vpax (DAX Studio › Advanced › Export Metrics), with hints.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Optional

SLOW_QUERY_MS = 1000
SLOW_RENDER_MS = 500
SLOW_OTHER_MS = 1000
BIG_RESULT_ROWS = 10_000


def _ts(v: Any) -> Optional[float]:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000
    except ValueError:
        return None


def _dur(e: dict) -> float:
    s, t = _ts(e.get("start")), _ts(e.get("end"))
    return max(0.0, t - s) if s is not None and t is not None else 0.0


def parse_performance_analyzer(data: bytes) -> dict:
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError("Not a Performance Analyzer export (expected the .json from the Performance analyzer pane › Export)") from e
    events = doc.get("events") if isinstance(doc, dict) else None
    if not isinstance(events, list) or not events:
        raise ValueError("No events in the file - record in Performance analyzer (Start recording, Refresh visuals), then Export")
    by_id = {e.get("id"): e for e in events if isinstance(e, dict) and e.get("id")}

    def lifecycle_of(e: dict) -> Optional[str]:
        seen, cur = set(), e
        while cur and cur.get("parentId") and cur["parentId"] not in seen:
            seen.add(cur["parentId"])
            p = by_id.get(cur["parentId"])
            if p is None:
                return None
            if p.get("name") == "Visual Container Lifecycle":
                return p["id"]
            cur = p
        return None

    actions = [e for e in events if e.get("name") == "User Action"]
    action_starts = sorted((_ts(a.get("start")) or 0, (a.get("metrics") or {}).get("sourceLabel") or "User action") for a in actions)
    rows: dict[str, dict] = {}
    for e in events:
        if e.get("name") != "Visual Container Lifecycle":
            continue
        m = e.get("metrics") or {}
        start = _ts(e.get("start")) or 0
        act = next((lbl for t, lbl in reversed(action_starts) if t <= start + 1), None)
        rows[e["id"]] = {"event_id": e["id"], "visual_id": m.get("visualId") or e.get("id"), "title": m.get("visualTitle") or "",
                         "type": m.get("visualType") or "", "action": (act or "").replace("UserAction_", ""),
                         "start": e.get("start"), "total_ms": round(_dur(e)), "dax_ms": 0, "render_ms": 0, "direct_query_ms": 0,
                         "rows": None, "query": "", "status": m.get("status") or ""}
    for e in events:
        name = e.get("name")
        if name not in ("Execute DAX Query", "Render", "Execute Direct Query"):
            continue
        lc = lifecycle_of(e)
        if lc not in rows:
            continue
        r = rows[lc]
        if name == "Execute DAX Query":
            r["dax_ms"] += round(_dur(e))
            m = e.get("metrics") or {}
            if m.get("QueryText") and not r["query"]:
                r["query"] = str(m["QueryText"])
            if m.get("RowCount") is not None:
                r["rows"] = (r["rows"] or 0) + int(m["RowCount"])
        elif name == "Render":
            r["render_ms"] += round(_dur(e))
        else:
            r["direct_query_ms"] += round(_dur(e))
    out = []
    for r in rows.values():
        r["other_ms"] = max(0, r["total_ms"] - r["dax_ms"] - r["render_ms"])
        out.append(r)
    out.sort(key=lambda r: -r["total_ms"])
    return {"version": doc.get("version"), "visuals": out, "actions": len(actions),
            "events": len(events)}


def _query_measures(query: str, measures: dict[str, str]) -> list[str]:
    """Measure names referenced in a DAX query, matched to the model ({lower name: name})."""
    found = []
    for ref in re.findall(r"(?<![\w'\]])\[([^\]]+)\]", query or ""):
        n = measures.get(ref.strip().lower())
        if n and n not in found:
            found.append(n)
    return found


def analyze_performance(parsed: dict, model=None) -> dict:
    measures = {m.name.lower(): m.name for m in (model.all_measures() if model else [])}
    visual_page, visual_by_id = {}, {}
    if model:
        for v in model.visuals:
            visual_page[str(v.id)] = v.page
            visual_by_id[str(v.id)] = v
    visuals = []
    for r in parsed["visuals"]:
        r = dict(r)
        mv = visual_by_id.get(str(r["visual_id"]))
        r["page"] = visual_page.get(str(r["visual_id"]))
        if mv is not None and not r["title"]:
            from ..engine.wiring import visual_label
            r["title"] = visual_label(mv)
        r["measures"] = _query_measures(r["query"], measures)
        f = []
        if r["dax_ms"] >= SLOW_QUERY_MS:
            f.append({"level": "high", "text": f"Slow DAX query ({r['dax_ms']:,} ms) - check the measures it uses"
                                               + (f": {', '.join(r['measures'][:3])}" if r["measures"] else "")})
        if r["direct_query_ms"] >= SLOW_QUERY_MS:
            f.append({"level": "high", "text": f"DirectQuery to the source took {r['direct_query_ms']:,} ms"})
        if r["render_ms"] >= SLOW_RENDER_MS:
            f.append({"level": "medium", "text": f"Slow to draw ({r['render_ms']:,} ms) - many data points or a custom visual"})
        if r["other_ms"] >= SLOW_OTHER_MS and r["other_ms"] > r["dax_ms"] + r["render_ms"]:
            f.append({"level": "medium", "text": f"Waited {r['other_ms']:,} ms for other visuals - too many visuals on the page"})
        if (r["rows"] or 0) >= BIG_RESULT_ROWS:
            f.append({"level": "medium", "text": f"Returns {r['rows']:,} rows - reduce the detail shown"})
        r["findings"] = f
        visuals.append(r)
    pages: dict[str, dict] = {}
    for r in visuals:
        p = pages.setdefault(r["page"] or "(page not matched)", {"page": r["page"] or "(page not matched)", "visuals": 0,
                                                                 "slowest_ms": 0, "dax_ms": 0})
        p["visuals"] += 1
        p["slowest_ms"] = max(p["slowest_ms"], r["total_ms"])
        p["dax_ms"] += r["dax_ms"]
    # measures ranked by the query time of the visuals that use them
    mtime: dict[str, dict] = {}
    for r in visuals:
        for m in r["measures"]:
            x = mtime.setdefault(m, {"measure": m, "visuals": 0, "dax_ms": 0, "max_ms": 0})
            x["visuals"] += 1
            x["dax_ms"] += r["dax_ms"]
            x["max_ms"] = max(x["max_ms"], r["dax_ms"])
    return {"visuals": visuals, "pages": sorted(pages.values(), key=lambda p: -p["slowest_ms"]),
            "measures": sorted(mtime.values(), key=lambda m: -m["max_ms"])[:25],
            "summary": {"visuals": len(visuals), "slow": sum(1 for r in visuals if r["findings"]),
                        "slowest_ms": max((r["total_ms"] for r in visuals), default=0),
                        "total_dax_ms": sum(r["dax_ms"] for r in visuals), "actions": parsed.get("actions", 0)}}


def vertipaq_view(stats: Optional[dict], usage_rows: Optional[list] = None) -> Optional[dict]:
    """Tables and columns by memory, with DAX Studio / VertiPaq Analyzer style hints."""
    if not stats:
        return None
    total = stats.get("total_bytes") or 0
    unused = {(r.get("table", "").lower(), r.get("name", "").lower()) for r in (usage_rows or [])
              if r.get("type") == "column" and r.get("status") in ("unused", "used_by_unused")}
    tables = sorted(stats.get("tables", {}).values(), key=lambda t: -(t.get("bytes") or 0))
    cols = []
    for key, c in (stats.get("columns") or {}).items():
        t, n = (key.split("|", 1) if isinstance(key, str) else key)
        hints = []
        card, size, dt = c.get("cardinality") or 0, c.get("bytes") or 0, str(c.get("data_type") or "").lower()
        if (t.lower(), n.lower()) in unused:
            hints.append("unused by the report - remove it (Model Usage › Clean up)")
        if dt in ("datetime", "date") and card > 50_000:
            hints.append("date-time with many distinct values - split date and time or round the time")
        if dt in ("string", "text") and card > 1_000_000:
            hints.append("very high-cardinality text - remove or move to a detail table")
        if dt in ("double", "decimal") and card > 1_000_000:
            hints.append("high-cardinality number - round it or use fixed decimal")
        if re.search(r"(^|_)(guid|uuid|rowid|row_id)$|^id$", n, re.I) and card > 100_000:
            hints.append("unique id column - keep only if used in relationships")
        cols.append({"table": c.get("table") or t, "column": c.get("column") or n, "bytes": size, "cardinality": card or None,
                     "data_type": c.get("data_type"), "share": round(100 * size / total, 1) if total else None, "hints": hints})
    cols.sort(key=lambda c: -c["bytes"])
    savings = sum(c["bytes"] for c in cols if any("unused" in h for h in c["hints"]))
    return {"source": stats.get("source"), "total_bytes": total,
            "tables": [{**t, "share": round(100 * (t.get("bytes") or 0) / total, 1) if total else None} for t in tables],
            "columns": cols[:60], "hinted": sum(1 for c in cols if c["hints"]), "unused_bytes": savings}


def is_read_only_dax(query: str) -> bool:
    """A DAX query (EVALUATE / DEFINE ... EVALUATE). executeQueries cannot change data, but reject anything else."""
    q = re.sub(r"//[^\n]*|--[^\n]*|/\*.*?\*/", " ", query or "", flags=re.S).strip()
    return bool(re.match(r"(?is)^(DEFINE\b.*\bEVALUATE\b|EVALUATE\b)", q))
