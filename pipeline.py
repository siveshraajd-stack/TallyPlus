"""End-to-end run: Tally -> raw cache -> star schema -> CSV/Excel + Power BI assets."""
from __future__ import annotations

import time
from datetime import date, datetime
from pathlib import Path
from typing import Callable

import pandas as pd

from . import insights
from .extract import extract
from .powerbi_gen import write_assets
from .schema import SCHEMA, conform, write_csv
from .transform import build_model


def write_excel(model: dict[str, pd.DataFrame], path: Path) -> None:
    with pd.ExcelWriter(path, engine="xlsxwriter", datetime_format="yyyy-mm-dd", date_format="yyyy-mm-dd") as xw:
        for t in SCHEMA:
            conform(model[t], t).to_excel(xw, sheet_name=t, index=False)
            xw.sheets[t].freeze_panes(1, 0)


def resolve_as_of(cfg: dict, company: dict, override: str | None) -> pd.Timestamp:
    val = override or cfg["model"]["as_of"]
    if val not in (None, "", "auto"):
        return pd.Timestamp(str(val)).normalize()
    today = pd.Timestamp(date.today())
    explicit_to = cfg["tally"]["to_date"] not in (None, "", "auto")
    return min(today, pd.Timestamp(company["to"])) if explicit_to else today


def run(cfg: dict, log: Callable[[str], None] = print, force: bool = False, recent: int | None = None,
        as_of: str | None = None, excel: bool = True, powerbi_folder: str | Path | None = None) -> dict:
    t0 = time.time()
    raw, company, stats = extract(cfg, log, force=force, recent_months=recent)
    log(f"Extraction mode: {stats['mode']}  ({stats['requests']} Tally requests)")
    asof = resolve_as_of(cfg, company, as_of)
    params = dict(cfg["model"], as_of=asof, to_date=company["to"], extracted_at=datetime.now().strftime("%Y-%m-%d %H:%M"))
    log(f"Building model as of {asof:%d-%b-%Y} ...")
    model = build_model(raw, company, params)

    out = Path(cfg["output"]["folder"])
    out.mkdir(parents=True, exist_ok=True)
    for t in SCHEMA:
        write_csv(model[t], t, out)
    if excel:
        write_excel(model, out / "TallyPulse_Model.xlsx")
    write_assets(powerbi_folder or cfg["output"].get("powerbi_folder", "powerbi"))
    log(f"Wrote {len(SCHEMA)} tables to {out.resolve()}" + (" (+ TallyPulse_Model.xlsx)" if excel else ""))
    summary(model, log)
    log(f"Done in {time.time() - t0:.1f}s")
    return model


def summary(model: dict[str, pd.DataFrame], log: Callable[[str], None] = print) -> None:
    h = model["insight_health"]
    score = float((h["score"] * h["weight"]).sum() / h["weight"].sum()) if len(h) else float("nan")
    b = model["fact_bill"]
    rec = b[(b["direction"] == "Receivable") & (b["status"] == "Open")]
    f = model["insight_findings"]
    log("")
    log("=" * 64)
    log(f"  Financial Health Index : {score:.0f}/100")
    log(f"  Receivables outstanding: {insights.inr(rec['outstanding'].sum())}   (overdue {insights.inr(rec.loc[rec['days_overdue'] > 0, 'outstanding'].sum())})")
    log(f"  Vouchers flagged       : {int(model['fact_voucher']['is_flagged'].sum())} of {len(model['fact_voucher'])}")
    log(f"  Findings               : {len(f)} ({int((f['severity'] == 'High').sum())} high)")
    for _, r in f.head(5).iterrows():
        log(f"    [{r['severity']:<6}] {r['title']}")
    fails = model["dq_report"][model["dq_report"]["status"] == "FAIL"]
    for _, r in fails.iterrows():
        log(f"  DATA CHECK FAILED: {r['check_name']} - {r['detail']}")
    log("=" * 64)
