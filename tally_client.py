"""Talks to Tally's built-in XML server.

The TDL request builder and the tagged-field response format (F01, F02, ...) follow the
approach used by dhananjay1405/tally-database-loader (MIT) - see NOTICE.md.
"""
from __future__ import annotations

import calendar
import html
import http.client
import re
import time
from datetime import date
from pathlib import Path
from typing import Callable

import pandas as pd
import yaml

DEF_PATH = Path(__file__).parent / "definitions" / "export.yaml"
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class TallyError(RuntimeError):
    pass


def load_definitions() -> dict[str, dict]:
    with open(DEF_PATH, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    return {t["name"]: t for section in raw.values() for t in section}


def tally_date(d: date) -> str:
    """Tally static-variable date format, e.g. 1-Apr-2026 (locale independent)."""
    return f"{d.day}-{_MONTHS[d.month - 1]}-{d.year}"


def _esc(s: str) -> str:
    return html.escape(s, quote=False)


# ----------------------------------------------------------------------------- TDL builder
def build_request(tbl: dict, from_date: date | None, to_date: date | None, company: str = "") -> str:
    x = ['<?xml version="1.0" encoding="utf-8"?><ENVELOPE><HEADER><VERSION>1</VERSION>'
         '<TALLYREQUEST>Export</TALLYREQUEST><TYPE>Data</TYPE><ID>TallyPulseReport</ID></HEADER>'
         '<BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>XML (Data Interchange)</SVEXPORTFORMAT>']
    if from_date:
        x.append(f"<SVFROMDATE>{tally_date(from_date)}</SVFROMDATE>")
    if to_date:
        x.append(f"<SVTODATE>{tally_date(to_date)}</SVTODATE>")
    if company:
        x.append(f"<SVCURRENTCOMPANY>{_esc(company)}</SVCURRENTCOMPANY>")
    x.append('</STATICVARIABLES><TDL><TDLMESSAGE><REPORT NAME="TallyPulseReport"><FORMS>MyForm</FORMS></REPORT>'
             '<FORM NAME="MyForm"><PARTS>MyPart01</PARTS></FORM>')

    routes = tbl["collection"].split(".")
    target = routes.pop(0)
    routes.insert(0, "MyCollection")
    n = len(routes)
    for i, r in enumerate(routes, 1):
        x.append(f'<PART NAME="MyPart{i:02d}"><LINES>MyLine{i:02d}</LINES>'
                 f'<REPEAT>MyLine{i:02d} : {r}</REPEAT><SCROLLED>Vertical</SCROLLED></PART>')
    for i in range(1, n):
        x.append(f'<LINE NAME="MyLine{i:02d}"><FIELDS>FldBlank</FIELDS><EXPLODE>MyPart{i + 1:02d}</EXPLODE></LINE>')

    fields = tbl["fields"]
    x.append(f'<LINE NAME="MyLine{n:02d}"><FIELDS>' + ",".join(f"Fld{i:02d}" for i in range(1, len(fields) + 1))
             + "</FIELDS></LINE>")
    for i, f in enumerate(fields, 1):
        x.append(f'<FIELD NAME="Fld{i:02d}"><SET>{_field_expr(f)}</SET><XMLTAG>F{i:02d}</XMLTAG></FIELD>')
    x.append('<FIELD NAME="FldBlank"><SET>""</SET></FIELD>')

    x.append(f'<COLLECTION NAME="MyCollection"><TYPE>{target}</TYPE>')
    if tbl.get("fetch"):
        x.append(f"<FETCH>{','.join(tbl['fetch'])}</FETCH>")
    flt = tbl.get("filters") or []
    if flt:
        x.append("<FILTER>" + ",".join(f"Fltr{j:02d}" for j in range(1, len(flt) + 1)) + "</FILTER>")
    x.append("</COLLECTION>")
    for j, f in enumerate(flt, 1):
        x.append(f'<SYSTEM TYPE="Formulae" NAME="Fltr{j:02d}">{f}</SYSTEM>')
    x.append("</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>")
    return "".join(x)


def _field_expr(f: dict) -> str:
    field, typ = f["field"], f["type"]
    if re.fullmatch(r"(\.\.)?[a-zA-Z0-9_]+", field):
        v = f"${field}"
        if typ == "text":
            return v
        if typ == "logical":
            return f"if {v} then 1 else 0"
        if typ == "date":
            return f'if $$IsEmpty:{v} then $$StrByCharCode:241 else $$PyrlYYYYMMDDFormat:{v}:"-"'
        if typ == "number":
            return f'if $$IsEmpty:{v} then "0" else $$StringFindAndReplace:($$String:{v}):"(-)":"-"'
        if typ == "amount":
            return (f'$$StringFindAndReplace:(if $$IsDebit:{v} then -$$NumValue:{v} else $$NumValue:{v}):"(-)":"-"')
        if typ == "quantity":
            return (f'$$StringFindAndReplace:(if $$IsInwards:{v} then $$Number:$$String:{v}:"TailUnits" '
                    f'else -$$Number:$$String:{v}:"TailUnits"):"(-)":"-"')
        if typ == "rate":
            return f"if $$IsEmpty:{v} then 0 else $$Number:{v}"
    return field


# ----------------------------------------------------------------------------- parser
_TAG = re.compile(r"<F(\d{2})>(.*?)</F\1>", re.S)
_NUMREF = re.compile(r"&#\d+;")


def parse_rows(xml: str, n_fields: int) -> list[list[str]]:
    rows: list[list[str]] = []
    cur: list[str] | None = None
    for m in _TAG.finditer(xml):
        idx = int(m.group(1))
        val = _NUMREF.sub("", m.group(2))
        val = html.unescape(val)
        val = re.sub(r"\s+", " ", val.replace("\t", " ")).strip()
        if val == "ñ":  # empty-date marker used by the TDL expression
            val = ""
        if idx == 1:
            cur = [""] * n_fields
            rows.append(cur)
        if cur is not None and 1 <= idx <= n_fields:
            cur[idx - 1] = val
    return rows


def to_frame(rows: list[list[str]], tbl: dict) -> pd.DataFrame:
    """String frame with the table's column names (typing is applied by cast_frame)."""
    cols = [f["name"] for f in tbl["fields"]]
    return pd.DataFrame(rows, columns=cols, dtype=object) if rows else pd.DataFrame({c: [] for c in cols}, dtype=object)


def cast_frame(df: pd.DataFrame, tbl: dict) -> pd.DataFrame:
    out = pd.DataFrame(index=df.index)
    for f in tbl["fields"]:
        s = df[f["name"]].astype(str) if len(df) else df[f["name"]]
        t = f["type"]
        if t == "text":
            out[f["name"]] = s.fillna("")
        elif t == "logical":
            out[f["name"]] = pd.to_numeric(s, errors="coerce").fillna(0).astype(int)
        elif t == "date":
            out[f["name"]] = pd.to_datetime(s, format="%Y-%m-%d", errors="coerce")
        else:  # number, amount, quantity, rate
            out[f["name"]] = pd.to_numeric(s.str.replace(",", "", regex=False), errors="coerce").fillna(0.0)
    return out


# ----------------------------------------------------------------------------- client
class TallyClient:
    def __init__(self, host="localhost", port=9000, company="", timeout=600, retries=3,
                 log: Callable[[str], None] = print):
        self.host, self.port, self.company = host, int(port), company or ""
        self.timeout, self.retries, self.log = timeout, max(1, int(retries)), log

    def post(self, xml: str) -> str:
        body = xml.encode("utf-16-le")
        last: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
                conn.request("POST", "/", body=body,
                             headers={"Content-Type": "text/xml;charset=utf-16", "Content-Length": str(len(body))})
                data = conn.getresponse().read()
                conn.close()
                return _decode(data)
            except (OSError, http.client.HTTPException) as exc:
                last = exc
                if attempt < self.retries:
                    time.sleep(1.5 * attempt)
        raise TallyError(
            f"Cannot reach Tally at {self.host}:{self.port} ({last}). Open Tally, load the company and enable "
            "F1 > Settings > Connectivity > Client/Server configuration (TallyPrime acts as: Both, port 9000).")

    def fetch(self, tbl: dict, from_date: date | None = None, to_date: date | None = None) -> pd.DataFrame:
        xml = self.post(build_request(tbl, from_date, to_date, self.company))
        if "<LINEERROR>" in xml.upper():
            m = re.search(r"<LINEERROR>(.*?)</LINEERROR>", xml, re.S | re.I)
            raise TallyError(f"Tally rejected request for {tbl['name']}: {m.group(1).strip() if m else xml[:200]}")
        return to_frame(parse_rows(xml, len(tbl["fields"])), tbl)

    def company_info(self, defs: dict) -> dict | None:
        df = cast_frame(self.fetch(defs["company_info"]), defs["company_info"])
        if df.empty:
            return None
        r = df.iloc[0]
        return {"name": r["name"], "books_from": r["books_from"], "last_voucher_date": r["last_voucher_date"],
                "alter_id_master": int(r["alter_id_master"]), "alter_id_transaction": int(r["alter_id_transaction"])}

    def list_companies(self, defs: dict) -> list[str]:
        df = self.fetch(defs["company_list"])
        return [v for v in df["name"].tolist() if v]


def _decode(data: bytes) -> str:
    if not data:
        return ""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        txt = data.decode("utf-16", errors="replace")
    elif b"\x00" in data[:40]:
        txt = data.decode("utf-16-le", errors="replace")
    else:
        txt = data.decode("utf-8", errors="replace")
    return txt.lstrip("\ufeff")


def month_chunks(start: date, end: date) -> list[tuple[date, date]]:
    out, cur = [], date(start.year, start.month, 1)
    while cur <= end:
        last = date(cur.year, cur.month, calendar.monthrange(cur.year, cur.month)[1])
        out.append((max(cur, start), min(last, end)))
        cur = date(cur.year + (cur.month == 12), 1 if cur.month == 12 else cur.month + 1, 1)
    return out
