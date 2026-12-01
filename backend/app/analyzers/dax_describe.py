"""Plain-language summary of any DAX expression.

Used for "What the DAX does" when a measure cannot be translated to SQL (time intelligence, ALL(), SELECTEDVALUE, ...):
the reader still gets what the measure does, in the same style as the translated descriptions ("sum of Sales.Amount").
Never raises - unknown syntax falls back to a shortened form of the expression.
"""
from __future__ import annotations

import re

MAX_LEN = 220

_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<lcom>//[^\n]*|--[^\n]*)
  | (?P<bcom>/\*.*?\*/)
  | (?P<str>"(?:[^"]|"")*")
  | (?P<col>(?:'(?:[^']|'')+'|[A-Za-z_][\w.]*)?\[[^\]]+\])
  | (?P<qtbl>'(?:[^']|'')+')
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<name>[A-Za-z_][\w.]*)
  | (?P<op>&&|\|\||<=|>=|<>|==|[-+*/^&=<>(),{}])
""", re.X | re.S)

AGG = {"SUM": "sum", "AVERAGE": "average", "MIN": "minimum", "MAX": "maximum", "COUNT": "count", "COUNTA": "count",
       "DISTINCTCOUNT": "distinct count", "DISTINCTCOUNTNOBLANK": "distinct count", "MEDIAN": "median",
       "COUNTBLANK": "count of blanks in", "PRODUCT": "product"}
ITER = {"SUMX": "sum", "AVERAGEX": "average", "MINX": "minimum", "MAXX": "maximum", "COUNTX": "count",
        "MEDIANX": "median", "CONCATENATEX": "text list"}
TIME = {"DATESYTD": "year to date", "DATESQTD": "quarter to date", "DATESMTD": "month to date",
        "SAMEPERIODLASTYEAR": "for the same period last year", "PREVIOUSYEAR": "for the previous year",
        "PREVIOUSQUARTER": "for the previous quarter", "PREVIOUSMONTH": "for the previous month",
        "PREVIOUSDAY": "for the previous day", "NEXTYEAR": "for the next year", "NEXTMONTH": "for the next month",
        "PARALLELPERIOD": "for a parallel period", "ENDOFMONTH": "at month end", "ENDOFYEAR": "at year end",
        "STARTOFMONTH": "at month start", "STARTOFYEAR": "at year start", "LASTDATE": "on the last date",
        "FIRSTDATE": "on the first date"}
TOTAL = {"TOTALYTD": "year to date", "TOTALQTD": "quarter to date", "TOTALMTD": "month to date"}
OPS = {"=": "=", "==": "=", "<>": "≠", "<": "<", ">": ">", "<=": "≤", ">=": "≥", "&&": "and", "||": "or",
       "+": "+", "-": "−", "*": "×", "/": "÷", "^": "^", "&": "&"}
PREC = [("||",), ("&&",), ("=", "==", "<>", "<", ">", "<=", ">="), ("&",), ("+", "-"), ("*", "/"), ("^",)]


class _P:
    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self, k=0):
        j = self.i + k
        return self.t[j] if j < len(self.t) else (None, None)

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def expect(self, v):
        if self.peek()[1] == v:
            self.i += 1

    # expression with operator precedence; returns a node
    def expr(self, lvl=0):
        if lvl == len(PREC):
            return self.unary()
        left = self.expr(lvl + 1)
        while True:
            kind, val = self.peek()
            up = val.upper() if kind == "name" else val
            if kind in ("op", "name") and up in PREC[lvl] or (lvl == 2 and kind == "name" and up == "IN"):
                self.take()
                right = self.expr(lvl + 1)
                left = ("bin", "in" if up == "IN" else up, left, right)
            else:
                return left

    def unary(self):
        kind, val = self.peek()
        if kind == "op" and val in "-+":
            self.take()
            return ("neg" if val == "-" else "pos", self.unary())
        if kind == "name" and val.upper() == "NOT" and self.peek(1)[1] != "(":
            self.take()
            return ("not", self.unary())
        return self.atom()

    def atom(self):
        kind, val = self.take()
        if kind is None:
            return ("raw", "")
        if kind == "op" and val == "(":
            e = self.expr()
            self.expect(")")
            return e
        if kind == "op" and val == "{":
            items = []
            while self.peek()[1] not in ("}", None):
                items.append(self.expr())
                if self.peek()[1] == ",":
                    self.take()
            self.expect("}")
            return ("list", items)
        if kind == "name" and self.peek()[1] == "(":
            self.take()
            args = []
            while self.peek()[1] not in (")", None):
                if self.peek()[1] == ",":                        # empty argument
                    args.append(("raw", ""))
                    self.take()
                    continue
                args.append(self.expr())
                if self.peek()[1] == ",":
                    self.take()
            self.expect(")")
            return ("call", val.upper(), args)
        if kind == "col":
            return ("col", val)
        if kind == "qtbl":
            return ("var", val[1:-1].replace("''", "'"))
        if kind == "str":
            return ("str", val[1:-1].replace('""', '"'))
        if kind == "num":
            return ("num", val)
        if kind == "name":
            return ("var", val)
        return ("raw", val)


def _col(ref: str) -> str:
    """'Sales'[Amount] -> Sales.Amount, [Total] -> [Total] (a measure)."""
    m = re.match(r"^(?:'((?:[^']|'')+)'|([A-Za-z_][\w.]*))?\[([^\]]+)\]$", ref)
    if not m:
        return ref
    table = (m.group(1) or "").replace("''", "'") or m.group(2)
    return f"{table}.{m.group(3)}" if table else f"[{m.group(3)}]"


def _paren(text: str, node=None) -> str:
    """Bracket a compound part so '(a − b) ÷ b' keeps its meaning."""
    simple = re.fullmatch(r"\[[^\]]+\]|[\w.' ]+\.[\w ]+|[\w.]+|'[^']*'", text) is not None and not re.search(r"\b(of|where|for|if|ignoring)\b", text)
    compound = (node is not None and node[0] == "bin" and node[1] not in ("*", "/", "^")) or (node is None and not simple)
    return f"({text})" if compound and not (text.startswith("(") and text.endswith(")")) else text


class _D:
    def __init__(self, vars_):
        self.vars = vars_

    def d(self, n) -> str:
        k = n[0]
        if k == "col":
            return _col(n[1])
        if k == "str":
            return f"'{n[1]}'"
        if k in ("num", "raw"):
            return n[1]
        if k == "var":
            v = self.vars.get(n[1].lower())
            return v if v and len(v) <= 90 else n[1]
        if k == "neg":
            return f"−{self.d(n[1])}"
        if k == "pos":
            return self.d(n[1])
        if k == "not":
            return f"not ({self.d(n[1])})"
        if k == "list":
            return "{" + ", ".join(self.d(x) for x in n[1]) + "}"
        if k == "bin":
            op, a, b = n[1], self.d(n[2]), self.d(n[3])

            def wrap(text, x):
                if x[0] == "bin":
                    return f"({text})" if op in ("*", "/", "^", "&&") and x[1] not in ("*", "/", "^") else text
                if x[0] == "var" and x[1].lower() in self.vars and op in ("*", "/", "-", "+", "^"):
                    return _paren(text)
                return text
            return f"{wrap(a, n[2])} {OPS.get(op, op)} {wrap(b, n[3])}"
        if k == "call":
            return self.call(n[1], n[2])
        return ""

    def tbl(self, n) -> str:
        if n[0] == "var" and n[1].lower() not in self.vars:
            return n[1]
        if n[0] == "call" and n[1] in ("ALL", "ALLSELECTED", "VALUES", "DISTINCT", "FILTER"):
            return self.d(n)
        return self.d(n).strip("'")

    def filt(self, n) -> str:
        if n[0] == "call":
            f, a = n[1], n[2]
            if f in ("ALL", "REMOVEFILTERS", "ALLEXCEPT", "ALLNOBLANKROW") and a:
                return f"ignoring filters on {', '.join(self.tbl(x) for x in a)}" if f != "ALLEXCEPT" else \
                    f"ignoring filters on {self.tbl(a[0])} except {', '.join(self.d(x) for x in a[1:])}"
            if f in ("ALL", "REMOVEFILTERS"):
                return "ignoring all filters"
            if f == "ALLSELECTED":
                return "within the current selection"
            if f == "KEEPFILTERS" and a:
                return self.filt(a[0])
            if f == "USERELATIONSHIP" and len(a) == 2:
                return f"using the relationship {self.d(a[0])} – {self.d(a[1])}"
            if f == "CROSSFILTER" and len(a) >= 2:
                return f"with cross-filtering {self.d(a[0])} – {self.d(a[1])}"
            if f == "TREATAS" and len(a) >= 2:
                return f"treating {self.d(a[0])} as {', '.join(self.d(x) for x in a[1:])}"
            if f == "FILTER" and len(a) == 2:
                return self.d(a[1])
            if f in TIME:
                return TIME[f]
            if f == "DATEADD" and len(a) == 3:
                return f"shifted by {self.d(a[1])} {self.d(a[2]).lower()}(s)"
            if f == "DATESBETWEEN" and len(a) == 3:
                return f"between {self.d(a[1])} and {self.d(a[2])}"
            if f == "DATESINPERIOD" and len(a) == 4:
                return f"in the {self.d(a[2]).lstrip('−')} {self.d(a[3]).lower()}(s) up to {self.d(a[1])}"
        return self.d(n)

    def call(self, f: str, a: list) -> str:
        d = self.d
        if f in AGG and a:
            return f"{AGG[f]} of {d(a[0])}"
        if f == "COUNTROWS":
            return f"count of {self.tbl(a[0])} rows" if a else "count of rows"
        if f in ITER and len(a) >= 2:
            return f"{ITER[f]} over {self.tbl(a[0])} of {d(a[1])}"
        if f in ("CALCULATE", "CALCULATETABLE") and a:
            fl = [self.filt(x) for x in a[1:]]
            if not fl:
                return d(a[0]) + " (in the current context)"
            mods = ("for ", "year to date", "quarter to date", "month to date", "in the ", "between ", "shifted ",
                    "at ", "on the ", "ignoring ", "within ", "using ", "with ", "treating ")
            lead = [x for x in fl if x.startswith(mods)]
            conds = [x for x in fl if not x.startswith(mods)]
            out = d(a[0])
            if lead:
                out += " " + ", ".join(lead)
            if conds:
                out += (", where " if lead else " where ") + " and ".join(conds)
            return out
        if f in TOTAL and len(a) >= 2:
            return f"{d(a[0])} {TOTAL[f]}"
        if f in TIME or f in ("DATEADD", "DATESBETWEEN", "DATESINPERIOD"):
            return f"dates {self.filt(('call', f, a))}"
        if f == "DIVIDE" and len(a) >= 2:
            num, den = d(a[0]), d(a[1])
            num = _paren(num, a[0]) if a[0][0] == "bin" else _paren(num)
            den = _paren(den, a[1]) if a[1][0] == "bin" else _paren(den)
            return f"{num} ÷ {den}" + (f" (or {d(a[2])} when dividing by zero)" if len(a) > 2 and a[2][0] != "raw" else "")
        if f == "IF" and len(a) >= 2:
            return f"if {d(a[0])} then {d(a[1])}" + (f", otherwise {d(a[2])}" if len(a) > 2 else "")
        if f == "IF.EAGER" and len(a) >= 2:
            return self.call("IF", a)
        if f == "SWITCH" and a:
            cases = (len(a) - 1) // 2
            subj = "the first true condition" if a[0][0] == "call" and a[0][1] == "TRUE" else d(a[0])
            return f"one of {cases} result(s) depending on {subj}"
        if f == "SELECTEDVALUE" and a:
            return f"the selected {d(a[0])}" + (f" (else {d(a[1])})" if len(a) > 1 else "")
        if f in ("HASONEVALUE", "HASONEFILTER") and a:
            return f"a single {d(a[0])} is selected"
        if f in ("ISFILTERED", "ISCROSSFILTERED") and a:
            return f"{d(a[0])} is filtered"
        if f == "ISINSCOPE" and a:
            return f"{d(a[0])} is the current level"
        if f == "ISBLANK" and a:
            return f"{d(a[0])} is blank"
        if f == "BLANK":
            return "blank"
        if f in ("TRUE", "FALSE"):
            return f.lower()
        if f in ("COALESCE",) and a:
            return " else ".join(d(x) for x in a)
        if f == "FORMAT" and a:
            return f"{d(a[0])} formatted" + (f" as {d(a[1])}" if len(a) > 1 else "")
        if f in ("PERCENTILE.INC", "PERCENTILE.EXC") and len(a) == 2:
            return f"{d(a[1])} percentile of {d(a[0])}"
        if f in ("PERCENTILEX.INC", "PERCENTILEX.EXC") and len(a) == 3:
            return f"{d(a[2])} percentile over {self.tbl(a[0])} of {d(a[1])}"
        if f == "RANKX" and len(a) >= 2:
            return f"rank of {d(a[1])} across {self.tbl(a[0])}"
        if f in ("LOOKUPVALUE",) and a:
            return f"{d(a[0])} looked up by " + ", ".join(f"{d(a[i])} = {d(a[i + 1])}" for i in range(1, len(a) - 1, 2))
        if f == "RELATED" and a:
            return f"related {d(a[0])}"
        if f in ("ABS", "ROUND", "ROUNDUP", "ROUNDDOWN", "INT", "TRUNC", "SQRT", "LOWER", "UPPER", "TRIM", "LEN") and a:
            return f"{f.lower()}({', '.join(d(x) for x in a)})"
        if f in ("CONCATENATE",) and a:
            return " & ".join(d(x) for x in a)
        if f in ("TODAY", "NOW", "UTCNOW", "UTCTODAY"):
            return f.lower() + "()"
        if f in ("VALUES", "DISTINCT") and a:
            return f"the values of {d(a[0])}"
        if f in ("ALL", "ALLSELECTED", "REMOVEFILTERS", "FILTER", "KEEPFILTERS", "USERELATIONSHIP", "TREATAS"):
            return self.filt(("call", f, a))
        if f in ("MAXA", "MINA") and a:
            return f"{'maximum' if f == 'MAXA' else 'minimum'} of {d(a[0])}"
        args = ", ".join(d(x) for x in a)
        return f"{f}({args[:80]}{'…' if len(args) > 80 else ''})"


def _tokens(expr: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        if not m:
            out.append(("raw", expr[pos]))
            pos += 1
            continue
        pos = m.end()
        if m.lastgroup not in ("ws", "lcom", "bcom"):
            out.append((m.lastgroup, m.group()))
    return out


def describe_dax(expr: str) -> str:
    """One readable line for a DAX expression; never raises."""
    try:
        toks = _tokens(expr or "")
        if not toks:
            return ""
        p = _P(toks)
        vars_: dict[str, str] = {}
        names: list[str] = []
        body = None
        while p.peek()[0] is not None:
            kind, val = p.peek()
            if kind == "name" and val.upper() == "VAR":
                p.take()
                name = p.take()[1]
                p.expect("=")
                node = p.expr()
                vars_[name.lower()] = _D(vars_).d(node)
                names.append(name)
            elif kind == "name" and val.upper() == "RETURN":
                p.take()
                body = p.expr()
                break
            else:
                body = p.expr()
                break
        if body is None:
            return ""
        text = _D(vars_).d(body)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > MAX_LEN:
            text = text[:MAX_LEN - 1].rstrip() + "…"
        return text
    except Exception:  # pragma: no cover - defensive: a summary must never break the page
        flat = re.sub(r"\s+", " ", expr or "").strip()
        return flat[:MAX_LEN - 1] + ("…" if len(flat) >= MAX_LEN else "")
