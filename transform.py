"""Raw Tally tables  ->  Power BI star schema (+ insight tables)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import __version__, insights

STANDARD_VTYPES = {
    "Sales", "Purchase", "Receipt", "Payment", "Journal", "Contra", "Credit Note", "Debit Note", "Sales Order",
    "Purchase Order", "Delivery Note", "Receipt Note", "Stock Journal", "Physical Stock", "Rejections In",
    "Rejections Out", "Memorandum", "Reversing Journal", "Payroll", "Attendance", "Job Work In Order",
    "Job Work Out Order", "Material In", "Material Out", "Manufacturing Journal"}
VTYPE_CATEGORY = {"Sales": "Sales", "Credit Note": "Sales", "Purchase": "Purchase", "Debit Note": "Purchase",
                  "Receipt": "Cash & Bank", "Payment": "Cash & Bank", "Contra": "Cash & Bank",
                  "Sales Order": "Orders", "Purchase Order": "Orders", "Delivery Note": "Orders", "Receipt Note": "Orders"}
PNL_HEAD = {"Sales Accounts": "Revenue", "Direct Incomes": "Direct Income", "Purchase Accounts": "COGS",
            "Direct Expenses": "COGS", "Indirect Expenses": "Opex", "Indirect Incomes": "Other Income"}
PARTY_GROUPS = [("Sundry Debtors", "Customer"), ("Sundry Creditors", "Supplier"), ("Bank Accounts", "Bank"),
                ("Cash-in-Hand", "Cash")]


def _chain(name: str, parents: dict[str, str]) -> list[str]:
    out, seen = [], set()
    while name and name not in seen:
        out.append(name)
        seen.add(name)
        name = parents.get(name, "")
    return out


def build_model(raw: dict[str, pd.DataFrame], company: dict, params: dict) -> dict[str, pd.DataFrame]:
    as_of: pd.Timestamp = params["as_of"]
    thr = int(params.get("anomaly_flag_threshold", 25))
    default_credit = int(params.get("default_credit_days", 30))
    weeks = int(params.get("forecast_weeks", 13))

    # ------------------------------------------------------------------ groups & ledgers
    g = raw["mst_group"].copy()
    parents = dict(zip(g["name"], g["parent"]))
    prim_attr = {r["name"]: (int(r["is_revenue"]), int(r["is_deemedpositive"])) for _, r in g[g["parent"] == ""].iterrows()}

    def nature(primary: str) -> str:
        rv, dp = prim_attr.get(primary, (None, None))
        if rv is None:
            return "Other"
        return {(1, 1): "Expense", (1, 0): "Income", (0, 1): "Asset", (0, 0): "Liability"}[(rv, dp)]

    chains = {n: _chain(n, parents) for n in g["name"]}
    dim_group = pd.DataFrame({"group": g["name"], "parent_group": g["parent"]})
    dim_group["primary_group"] = dim_group["group"].map(lambda n: chains[n][-1] if chains[n] else n)
    dim_group["group_path"] = dim_group["group"].map(lambda n: " > ".join(reversed(chains[n])))

    led = raw["mst_ledger"].copy()
    ch = led["parent"].map(lambda p: chains.get(p) or ([p] if p else []))
    dim_ledger = pd.DataFrame({
        "ledger": led["name"], "guid": led["guid"], "parent_group": led["parent"],
        "primary_group": ch.map(lambda c: c[-1] if c else ""),
        "group_path": ch.map(lambda c: " > ".join(reversed(c))),
        "state": led["mailing_state"], "gstin": led["gstn"], "pan": led["it_pan"],
        "credit_days": led["bill_credit_period"].round().astype(int),
        "opening_balance": led["opening_balance"], "closing_balance": led["closing_balance"]})
    dim_ledger["nature"] = dim_ledger["primary_group"].map(nature)
    dim_ledger["pnl_head"] = dim_ledger["primary_group"].map(PNL_HEAD).fillna("")

    def ptype(c):
        for grp, t in PARTY_GROUPS:
            if grp in c:
                return t
        return "Other"
    dim_ledger["party_type"] = ch.map(ptype)
    dim_ledger = dim_ledger.drop_duplicates("ledger").reset_index(drop=True)

    # ------------------------------------------------------------------ voucher types
    vt = raw["mst_vouchertype"].copy()
    vparents = dict(zip(vt["name"], vt["parent"]))

    def vclass(name: str) -> str:
        cur = name
        for _ in range(10):
            if cur in STANDARD_VTYPES or not vparents.get(cur):
                return cur
            cur = vparents[cur]
        return name
    all_types = sorted(set(vt["name"]) | set(raw["trn_voucher"]["voucher_type"]))
    dim_vt = pd.DataFrame({"voucher_type": all_types})
    dim_vt["parent_type"] = dim_vt["voucher_type"].map(lambda n: vparents.get(n, ""))
    dim_vt["voucher_class"] = dim_vt["voucher_type"].map(vclass)
    dim_vt["category"] = dim_vt["voucher_class"].map(lambda c: VTYPE_CATEGORY.get(c, "Journals & Others"))
    cls_map = dict(zip(dim_vt["voucher_type"], dim_vt["voucher_class"]))

    # ------------------------------------------------------------------ vouchers
    v = raw["trn_voucher"].copy()
    acc, inv = raw["trn_accounting"].copy(), raw["trn_inventory"].copy()
    v["voucher_class"] = v["voucher_type"].map(cls_map)
    credit_tot = acc[acc["amount"] > 0].groupby("guid")["amount"].sum()
    inv_tot = inv.assign(a=inv["amount"].abs()).groupby("guid")["a"].sum()
    v["total_amount"] = v["guid"].map(credit_tot).fillna(0.0)
    fallback = v["total_amount"] == 0
    v.loc[fallback, "total_amount"] = v.loc[fallback, "guid"].map(inv_tot).fillna(0.0)
    v["entry_count"] = v["guid"].map(acc.groupby("guid").size()).fillna(0).astype(int)
    fv = pd.DataFrame({
        "voucher_key": v["guid"], "date": v["date"], "voucher_type": v["voucher_type"], "voucher_class": v["voucher_class"],
        "voucher_number": v["voucher_number"], "reference_number": v["reference_number"], "party": v["party_name"],
        "narration": v["narration"], "place_of_supply": v["place_of_supply"], "is_invoice": v["is_invoice"],
        "total_amount": v["total_amount"].round(2), "entry_count": v["entry_count"]})
    fv = fv.dropna(subset=["date"]).sort_values(["date", "voucher_number"]).reset_index(drop=True)

    # ------------------------------------------------------------------ ledger-entry & inventory facts
    hdr = fv[["voucher_key", "date", "voucher_type", "voucher_class", "voucher_number", "party"]]
    fle = acc.rename(columns={"guid": "voucher_key"}).merge(hdr, on="voucher_key", how="inner")
    lmap = dim_ledger.set_index("ledger")
    fle["primary_group"] = fle["ledger"].map(lmap["primary_group"]).fillna("")
    fle["pnl_head"] = fle["ledger"].map(lmap["pnl_head"]).fillna("")
    fle["debit"] = (-fle["amount"]).clip(lower=0)
    fle["credit"] = fle["amount"].clip(lower=0)

    fi = inv.rename(columns={"guid": "voucher_key", "item": "item", "quantity": "quantity"}).merge(hdr, on="voucher_key", how="inner")
    is_sale = fi["voucher_class"].isin(["Sales", "Credit Note"])
    is_buy = fi["voucher_class"].isin(["Purchase", "Debit Note"])
    fi["sales_qty"] = np.where(is_sale, -fi["quantity"], 0.0)
    fi["sales_value"] = np.where(is_sale, fi["amount"], 0.0)
    fi["purchase_qty"] = np.where(is_buy, fi["quantity"], 0.0)
    fi["purchase_value"] = np.where(is_buy, -fi["amount"], 0.0)

    fv, benford, gaps, bad_parties = insights.detect_anomalies(fv, thr, fi)

    # ------------------------------------------------------------------ bills / parties
    bills, stats = insights.build_bills(dim_ledger, raw["mst_opening_bill_allocation"], raw["trn_bill"],
                                        raw["trn_voucher"][["guid", "date"]], as_of, default_credit)
    pa = insights.party_analytics(dim_ledger, fv, bills, stats, as_of)
    dim_ledger = dim_ledger.merge(pa, on="ledger", how="left")

    # ------------------------------------------------------------------ stock items
    si = raw["mst_stock_item"].copy()
    items = pd.DataFrame({
        "item": si["name"], "guid": si["guid"], "parent_group": si["parent"], "category": si["category"], "uom": si["uom"],
        "hsn_code": si["gst_hsn_code"], "gst_rate": si["gst_rate"], "opening_qty": si["opening_balance"],
        "closing_qty": si["closing_balance"], "closing_rate": si["closing_rate"].abs(), "closing_value": si["closing_value"].abs()})
    items = items.drop_duplicates("item").reset_index(drop=True)
    sales = fi[(fi["sales_qty"] != 0) & (fi["date"] <= as_of)]
    s12 = sales[sales["date"] > as_of - pd.Timedelta(days=365)]
    s90 = sales[sales["date"] > as_of - pd.Timedelta(days=90)]
    pos_sales = sales[sales["sales_qty"] > 0]
    items["last_sale_date"] = pos_sales.groupby("item")["date"].max().reindex(items["item"]).values
    items["last_sale_date"] = pd.to_datetime(items["last_sale_date"])
    items["sales_qty_90d"] = s90.groupby("item")["sales_qty"].sum().reindex(items["item"]).fillna(0.0).values
    items["sales_value_12m"] = s12.groupby("item")["sales_value"].sum().reindex(items["item"]).fillna(0.0).values
    items["days_since_last_sale"] = (as_of - items["last_sale_date"]).dt.days
    rate = items["sales_qty_90d"] / 90
    items["days_of_cover"] = (items["closing_qty"] / rate).where(rate > 0)
    items["abc_class"] = ""
    pos = items[items["sales_value_12m"] > 0].sort_values("sales_value_12m", ascending=False)
    if len(pos):
        tot = pos["sales_value_12m"].sum()
        cp = pos["sales_value_12m"].cumsum() / tot - pos["sales_value_12m"] / tot
        items.loc[pos.index, "abc_class"] = np.where(cp < 0.70, "A", np.where(cp < 0.90, "B", "C"))
    dss = items["days_since_last_sale"]
    items["stock_status"] = np.select(
        [items["closing_qty"] < 0, items["closing_qty"] == 0, dss.isna() | (dss > 90), dss > 45],
        ["Negative stock", "No stock", "Dead stock", "Slow moving"], default="Active")

    # ------------------------------------------------------------------ cash forecast
    cash = float(-dim_ledger.loc[dim_ledger["party_type"].isin(["Bank", "Cash"]), "closing_balance"].sum())
    ex = fle[(fle["primary_group"].isin(["Indirect Expenses", "Direct Expenses"])) & (fle["date"] > as_of - pd.Timedelta(days=90))
             & (fle["date"] <= as_of)]
    opex_week = float(-ex["amount"].sum() / 90 * 7)
    fc = insights.forecast(bills, as_of, weeks, cash, max(opex_week, 0.0))

    # ------------------------------------------------------------------ health, DQ, findings
    health = insights.health(bills, fv, fle, dim_ledger, dim_ledger, as_of)
    dq = data_quality(raw, fv, fle, acc, dim_ledger, bills, v, as_of, params, set(vt["name"]))
    finds = insights.findings(dim_ledger, fv, bills, fc, gaps, benford, items, health, as_of, dq)

    # ------------------------------------------------------------------ dates & company
    d0 = min([x for x in (fv["date"].min(), pd.Timestamp(company["books_from"]) if pd.notna(company.get("books_from")) else pd.NaT) if pd.notna(x)] or [as_of])
    d1 = max(fv["date"].max() if len(fv) else as_of, as_of + pd.Timedelta(days=7 * weeks + 14))
    dim_date = make_dim_date(d0, d1, as_of)
    dim_company = pd.DataFrame([{
        "company": company["name"], "books_from": company.get("books_from"), "data_from": fv["date"].min() if len(fv) else pd.NaT,
        "data_to": fv["date"].max() if len(fv) else pd.NaT, "as_of": as_of, "extracted_at": params.get("extracted_at", ""),
        "tallypulse_version": __version__, "alter_id_master": company.get("alter_id_master", 0),
        "alter_id_transaction": company.get("alter_id_transaction", 0), "voucher_count": len(fv)}])

    return {"dim_date": dim_date, "dim_company": dim_company, "dim_ledger": dim_ledger, "dim_stock_item": items,
            "dim_voucher_type": dim_vt, "fact_voucher": fv, "fact_ledger_entry": fle, "fact_inventory": fi,
            "fact_bill": bills, "fact_cashflow_forecast": fc, "insight_findings": finds, "insight_health": health,
            "insight_benford": benford, "insight_number_gaps": gaps, "dq_report": dq}


def make_dim_date(d0: pd.Timestamp, d1: pd.Timestamp, as_of: pd.Timestamp) -> pd.DataFrame:
    start = pd.Timestamp(d0.year, 1, 1)
    end = pd.Timestamp(d1.year, 12, 31)
    d = pd.DataFrame({"date": pd.date_range(start, end, freq="D")})
    dt = d["date"].dt
    d["year"], d["month_no"], d["quarter"] = dt.year, dt.month, dt.quarter
    d["month_name"] = dt.strftime("%b")
    d["year_month"] = dt.strftime("%Y-%m")
    d["year_month_sort"] = dt.year * 100 + dt.month
    d["fy_start_year"] = np.where(dt.month >= 4, dt.year, dt.year - 1)
    d["fy"] = "FY " + d["fy_start_year"].astype(str) + "-" + ((d["fy_start_year"] + 1) % 100).astype(str).str.zfill(2)
    d["fy_month_no"] = (dt.month - 4) % 12 + 1
    d["fy_quarter"] = "Q" + ((d["fy_month_no"] - 1) // 3 + 1).astype(str)
    d["week_start"] = d["date"] - pd.to_timedelta(dt.dayofweek, unit="D")
    d["day_name"] = dt.strftime("%a")
    d["day_of_week"] = dt.dayofweek + 1
    d["is_weekend"] = (dt.dayofweek >= 5).astype(int)
    d["is_future"] = (d["date"] > as_of).astype(int)
    return d


def data_quality(raw, fv, fle, acc, dim_ledger, bills, v, as_of, params, vt_master) -> pd.DataFrame:
    rows = []

    def add(name, status, value, detail):
        rows.append([name, status, float(value), detail])

    add("Vouchers extracted", "OK" if len(fv) else "WARN", len(fv),
        f"{len(fv)} vouchers, {len(acc)} accounting entries, {len(raw['trn_inventory'])} inventory lines")
    if len(acc):
        bal = acc.groupby("guid")["amount"].sum()
        bad = int((bal.abs() > 0.01).sum())
        add("Unbalanced vouchers", "FAIL" if bad else "OK", bad,
            "Debits and credits differ in " + str(bad) + " voucher(s) - extraction may be incomplete" if bad else "Every voucher balances to zero")
    orphan_entries = int((~acc["guid"].isin(fv["voucher_key"])).sum()) if len(acc) else 0
    add("Entries without voucher header", "WARN" if orphan_entries else "OK", orphan_entries,
        "Ledger entries whose voucher was filtered out (cancelled/optional) or missing" if orphan_entries else "All entries have a header")
    unknown = int((~fle["ledger"].isin(dim_ledger["ledger"])).sum()) if len(fle) else 0
    add("Entries on unknown ledgers", "WARN" if unknown else "OK", unknown, "Ledger not found in master (renamed/deleted?)" if unknown else "All ledgers resolve")
    if len(bills):
        orph = int(bills["is_orphan"].sum())
        add("Orphan bill references", "WARN" if orph else "OK", orph,
            "Bills settled in-period but created before the extracted period - extend from_date for accurate aging" if orph else "Every bill has an origin entry")
    # bills vs ledger balances
    if params.get("to_date") is None or pd.Timestamp(params["to_date"]) <= as_of:
        pty = dim_ledger[dim_ledger["party_type"].isin(["Customer", "Supplier"])]
        if len(pty) and len(bills):
            tot = bills[bills["status"] != "Settled"].groupby("ledger")["outstanding"].sum()
            exp = np.where(pty["party_type"] == "Customer", -pty["closing_balance"], pty["closing_balance"])
            diff = (pty["ledger"].map(tot).fillna(0.0).values - exp)
            mism = int((np.abs(diff) > 1.0).sum())
            add("Bills reconcile to ledger balances", "WARN" if mism else "OK", mism,
                f"{mism} party ledger(s) where open bills differ from the ledger closing balance (on-account/unallocated entries)" if mism
                else "Open bills equal ledger closing balances for every party")
    future = int((fv["date"] > as_of).sum()) if len(fv) else 0
    add("Vouchers dated after as-of date", "INFO", future, "Included in facts, excluded from aging and forecasts")
    missing_vt = sorted(set(raw["trn_voucher"]["voucher_type"]) - vt_master)
    add("Voucher types without master record", "INFO" if missing_vt else "OK", len(missing_vt), ", ".join(missing_vt[:5]) or "None")
    parties = dim_ledger[dim_ledger["party_type"].isin(["Customer", "Supplier"])]
    nog = int((parties["gstin"] == "").sum()) if len(parties) else 0
    add("Parties without GSTIN", "INFO", nog, f"{nog} of {len(parties)} customer/supplier ledgers have no GSTIN recorded")
    return pd.DataFrame(rows, columns=["check_name", "status", "value", "detail"])
