"""Analytics layer.  Every function is pure (DataFrames in, DataFrames out) so it is easy to test.

Sign convention (same as the extractor / reference repo): Debit = negative, Credit = positive.
"""
from __future__ import annotations

import re

import numpy as np
import pandas as pd

ORIGIN_KINDS = {"new ref", "advance", "opening", "on account"}
BENFORD = np.array([np.log10(1 + 1 / d) for d in range(1, 10)])
CHI2_P01_DF8 = 20.09          # critical chi-square value, p = 0.01, 8 d.o.f.
MIN_BENFORD_N = 40


def inr(x: float) -> str:
    """Indian digit grouping, e.g. 1234567 -> ₹12,34,567"""
    v = int(round(float(x)))
    neg, s = v < 0, str(abs(v))
    if len(s) > 3:
        head, tail, parts = s[:-3], s[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return ("-" if neg else "") + "₹" + s


# ============================================================================ bills / receivables
def build_bills(ledger: pd.DataFrame, open_bills: pd.DataFrame, trn_bill: pd.DataFrame, vouchers: pd.DataFrame,
                as_of: pd.Timestamp, default_credit: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (fact_bill, party_delay_stats)."""
    cols = ["bill_key", "ledger", "bill_name", "direction", "bill_date", "due_date", "credit_days", "original_amount",
            "outstanding", "status", "age_days", "days_overdue", "aging_bucket", "aging_sort", "last_settlement_date",
            "pay_delay_days", "expected_date", "collection_probability", "expected_amount", "is_orphan"]
    parties = ledger[ledger["party_type"].isin(["Customer", "Supplier"])][["ledger", "party_type", "credit_days"]]
    frames = []
    if len(open_bills):
        o = open_bills.rename(columns={"name": "bill", "opening_balance": "amount", "bill_date": "date",
                                       "bill_credit_period": "credit"}).copy()
        o["kind"] = np.where(o["is_advance"] == 1, "advance", "opening")
        frames.append(o[["ledger", "bill", "date", "amount", "kind", "credit"]])
    if len(trn_bill) and len(vouchers):
        t = trn_bill.merge(vouchers[["guid", "date"]], on="guid", how="inner")
        t = t.rename(columns={"name": "bill", "billtype": "kind", "bill_credit_period": "credit"})
        t["kind"] = t["kind"].astype(str).str.strip().str.lower()
        t["bill"] = np.where(t["bill"].astype(str).str.strip() == "", "On Account", t["bill"])
        frames.append(t[["ledger", "bill", "date", "amount", "kind", "credit"]])
    if not frames:
        return pd.DataFrame(columns=cols), pd.DataFrame(columns=["ledger", "settled_bills", "avg_pay_delay_days", "median_delay"])
    ev = pd.concat(frames, ignore_index=True)
    ev = ev[ev["ledger"].isin(parties["ledger"]) & (ev["date"].notna()) & (ev["date"] <= as_of)].copy()
    if ev.empty:
        return pd.DataFrame(columns=cols), pd.DataFrame(columns=["ledger", "settled_bills", "avg_pay_delay_days", "median_delay"])
    ev["is_origin"] = ev["kind"].isin(ORIGIN_KINDS)
    key = ["ledger", "bill"]
    g = ev.groupby(key)
    b = pd.DataFrame({"net": g["amount"].sum(), "first_any": g["date"].min()})
    org = ev[ev["is_origin"]]
    b["first_origin"] = org.groupby(key)["date"].min()
    b["origin_amt"] = org.groupby(key)["amount"].sum().abs()
    pos_credit = org[org["credit"] > 0]
    b["bill_credit"] = pos_credit.groupby(key)["credit"].first()
    b["last_settle"] = ev[~ev["is_origin"]].groupby(key)["date"].max()
    b = b.reset_index().merge(parties, on="ledger", how="left")

    b["is_orphan"] = b["first_origin"].isna().astype(int)
    b["bill_date"] = b["first_origin"].fillna(b["first_any"])
    b["original_amount"] = np.where(b["is_orphan"] == 1, b["net"].abs(), b["origin_amt"].fillna(b["net"].abs()))
    b["direction"] = np.where(b["party_type"] == "Customer", "Receivable", "Payable")
    b["outstanding"] = np.where(b["direction"] == "Receivable", -b["net"], b["net"]).round(2)
    cd = b["bill_credit"].where(b["bill_credit"] > 0, b["credit_days"].where(b["credit_days"] > 0, default_credit))
    b["credit_days"] = cd.fillna(default_credit).astype(int)
    b["due_date"] = b["bill_date"] + pd.to_timedelta(b["credit_days"], unit="D")
    b["status"] = np.where(b["outstanding"].abs() < 0.5, "Settled", np.where(b["outstanding"] < 0, "Credit/Advance", "Open"))
    is_open = b["status"] == "Open"
    b["age_days"] = np.where(is_open, (as_of - b["bill_date"]).dt.days, 0)
    b["days_overdue"] = np.where(is_open, np.maximum(0, (as_of - b["due_date"]).dt.days), 0)
    b["aging_bucket"] = np.select(
        [b["status"] == "Settled", b["status"] == "Credit/Advance", ~is_open, b["days_overdue"] == 0,
         b["days_overdue"] <= 30, b["days_overdue"] <= 60, b["days_overdue"] <= 90],
        ["Settled", "Credit/Advance", "", "Not Due", "1-30 days", "31-60 days", "61-90 days"], default="90+ days")
    b["aging_sort"] = b["aging_bucket"].map({"Not Due": 0, "1-30 days": 1, "31-60 days": 2, "61-90 days": 3,
                                             "90+ days": 4, "Credit/Advance": 5, "Settled": 6}).fillna(9).astype(int)
    b["last_settlement_date"] = b["last_settle"]
    settled = (b["status"] == "Settled") & b["last_settle"].notna() & (b["is_orphan"] == 0)
    b["pay_delay_days"] = np.where(settled, (b["last_settle"] - b["due_date"]).dt.days, np.nan)

    # ---- party payment behaviour (customers: how late they pay; suppliers: how late we pay)
    s = b[settled & b["pay_delay_days"].notna()]
    stats = (s.groupby("ledger")["pay_delay_days"].agg(settled_bills="count", avg_pay_delay_days="mean", median_delay="median")
             .reset_index()) if len(s) else pd.DataFrame(columns=["ledger", "settled_bills", "avg_pay_delay_days", "median_delay"])
    g_med = float(s.loc[s["direction"] == "Receivable", "pay_delay_days"].median()) if (s["direction"] == "Receivable").any() else 0.0
    if np.isnan(g_med):
        g_med = 0.0

    # ---- expected collection date & probability (Bayesian-style shrinkage towards the book-wide median)
    k = 3.0
    if len(stats):
        st = stats.set_index("ledger")
        n = b["ledger"].map(st["settled_bills"]).fillna(0).astype(float)
        pm = b["ledger"].map(st["median_delay"]).fillna(0).astype(float)
    else:
        n = pd.Series(0.0, index=b.index)
        pm = pd.Series(0.0, index=b.index)
    shrunk = (n * pm + k * g_med) / (n + k)
    exp_date = b["due_date"] + pd.to_timedelta(shrunk.round(), unit="D")
    beyond = (as_of - exp_date).dt.days
    rec_open = is_open & (b["direction"] == "Receivable")
    pay_open = is_open & (b["direction"] == "Payable")
    prob = np.where(rec_open, np.where(beyond <= 0, 0.95, np.maximum(0.15, 0.95 * np.exp(-beyond.clip(lower=0) / 90))),
                    np.where(pay_open, 1.0, 0.0))
    b["collection_probability"] = prob
    rec_date = exp_date.where(beyond <= 0, as_of + pd.Timedelta(days=14))
    pay_date = b["due_date"].where(b["due_date"] >= as_of, as_of + pd.Timedelta(days=7))
    b["expected_date"] = rec_date.where(rec_open, pay_date.where(pay_open))
    b["expected_amount"] = np.where(is_open, b["outstanding"] * prob, 0.0).round(2)
    b["bill_key"] = b["ledger"] + "|" + b["bill"]
    b = b.rename(columns={"bill": "bill_name"})
    return b[cols].sort_values(["ledger", "bill_date"]).reset_index(drop=True), stats


# ============================================================================ party analytics
def party_analytics(ledger: pd.DataFrame, fv: pd.DataFrame, bills: pd.DataFrame, stats: pd.DataFrame,
                    as_of: pd.Timestamp) -> pd.DataFrame:
    """One row per ledger with customer/supplier analytics (blank for non-party ledgers)."""
    idx = pd.Index(ledger["ledger"], name="ledger")
    ptype = ledger.set_index("ledger")["party_type"]
    parts: dict[str, list[pd.Series]] = {}

    def put(name: str, s: pd.Series):
        parts.setdefault(name, []).append(s)

    def col(name: str, dtype="float64") -> pd.Series:
        if name in parts:
            return pd.concat(parts[name]).reindex(idx)
        return pd.Series(np.nan if dtype != "object" else "", index=idx, dtype=dtype)

    win_start = as_of - pd.Timedelta(days=365)
    f = fv[(fv["date"] <= as_of) & (fv["party"] != "")]
    for pt, inv_cls, ret_cls in (("Customer", "Sales", "Credit Note"), ("Supplier", "Purchase", "Debit Note")):
        names = ptype[ptype == pt].index
        if len(names) == 0:
            continue
        inv = f[(f["voucher_class"] == inv_cls) & f["party"].isin(names)]
        ret = f[(f["voucher_class"] == ret_cls) & f["party"].isin(names)]
        i12, r12 = inv[inv["date"] > win_start], ret[ret["date"] > win_start]
        tot = inv.groupby("party")["total_amount"].sum().sub(ret.groupby("party")["total_amount"].sum(), fill_value=0)
        b12 = i12.groupby("party")["total_amount"].sum().sub(r12.groupby("party")["total_amount"].sum(), fill_value=0)
        put("billing_total", tot.reindex(names).fillna(0))
        put("billing_12m", b12.reindex(names).fillna(0))
        put("invoices_12m", i12.groupby("party").size().reindex(names).fillna(0))
        put("first_invoice_date", inv.groupby("party")["date"].min().reindex(names))
        put("last_invoice_date", inv.groupby("party")["date"].max().reindex(names))
        if len(inv):
            dd = inv[["party", "date"]].drop_duplicates().sort_values(["party", "date"])
            dd["gap"] = dd.groupby("party")["date"].diff().dt.days.astype(float)
            med_gap = dd.groupby("party")["gap"].median().where(dd.groupby("party").size() >= 3)
            put("median_gap_days", med_gap.reindex(names).astype(float))
        else:
            put("median_gap_days", pd.Series(np.nan, index=names, dtype="float64"))
        v = b12.reindex(names).fillna(0).astype(float)           # ABC (Pareto) on trailing-12-month billing
        pos = v[v > 0].sort_values(ascending=False)
        abc = pd.Series("", index=names, dtype="object")
        share = pd.Series(np.nan, index=names)
        if len(pos):
            total = pos.sum()
            cum_prev = pos.cumsum() / total - pos / total
            abc.loc[pos.index] = np.where(cum_prev < 0.70, "A", np.where(cum_prev < 0.90, "B", "C"))
            share.loc[pos.index] = pos / total
        put("abc_class", abc)
        put("share_of_billing", share)

    out = pd.DataFrame(index=idx)
    for c in ("billing_12m", "billing_total", "invoices_12m", "median_gap_days", "share_of_billing"):
        out[c] = col(c)
    out["first_invoice_date"] = col("first_invoice_date", "datetime64[ns]") if "first_invoice_date" in parts else pd.NaT
    out["last_invoice_date"] = col("last_invoice_date", "datetime64[ns]") if "last_invoice_date" in parts else pd.NaT
    out["abc_class"] = col("abc_class", "object") if "abc_class" in parts else ""
    out["abc_class"] = out["abc_class"].fillna("")
    last = pd.to_datetime(out["last_invoice_date"])
    dsl = (as_of - last).dt.days.astype(float)
    out["days_since_last_invoice"] = dsl
    gap = out["median_gap_days"].astype(float)
    out["lapse_ratio"] = (dsl / gap).where(gap > 0)

    # ---- customer segmentation: transparent rules, no black box
    seg = pd.Series("", index=idx, dtype="object")
    cust = ptype[ptype == "Customer"].index
    if len(cust):
        c = out.loc[cust]
        f12, m12 = c["invoices_12m"].astype(float), c["billing_12m"].astype(float)
        active = c[f12 > 0]
        q75_f = active["invoices_12m"].astype(float).quantile(0.75) if len(active) else 0
        q75_m = active["billing_12m"].astype(float).quantile(0.75) if len(active) else 0
        med_f = active["invoices_12m"].astype(float).median() if len(active) else 0
        first_age = (as_of - pd.to_datetime(c["first_invoice_date"])).dt.days
        d = c["days_since_last_invoice"].astype(float)
        sg = np.select(
            [c["last_invoice_date"].isna(), d > 180, (first_age <= 120),
             (d > 90) | ((c["lapse_ratio"].astype(float) > 3) & (d > 45)),
             (d <= 45) & (f12 >= q75_f) & (m12 >= q75_m), f12 >= med_f],
            ["Dormant", "Lost", "New", "At Risk", "Champion", "Loyal"], default="Occasional")
        seg.loc[cust] = sg
    out["customer_segment"] = seg

    # ---- outstanding, overdue, payment behaviour, risk
    party_idx = ptype[ptype.isin(["Customer", "Supplier"])].index
    for name in ("outstanding", "overdue_amount", "max_days_overdue", "avg_pay_delay_days", "settled_bills"):
        out[name] = np.nan
    open_total = pd.Series(0.0, index=idx)
    wdo = pd.Series(0.0, index=idx)
    if len(bills):
        nonsettled = bills[bills["status"] != "Settled"]
        op = bills[bills["status"] == "Open"]
        out["outstanding"] = nonsettled.groupby("ledger")["outstanding"].sum().reindex(idx)
        out["overdue_amount"] = op[op["days_overdue"] > 0].groupby("ledger")["outstanding"].sum().reindex(idx)
        out["max_days_overdue"] = op.groupby("ledger")["days_overdue"].max().reindex(idx).astype(float)
        open_total = op.groupby("ledger")["outstanding"].sum().reindex(idx).fillna(0.0)
        wd = (op["outstanding"] * op["days_overdue"]).groupby(op["ledger"]).sum()
        wdo = (wd / op.groupby("ledger")["outstanding"].sum().replace(0, np.nan)).reindex(idx).fillna(0.0)
    if len(stats):
        st = stats.set_index("ledger")
        out["avg_pay_delay_days"] = st["avg_pay_delay_days"].reindex(idx).astype(float)
        out["settled_bills"] = st["settled_bills"].reindex(idx).astype(float)
    for name in ("outstanding", "overdue_amount", "max_days_overdue"):
        out.loc[party_idx, name] = out.loc[party_idx, name].fillna(0)
    out.loc[party_idx, "settled_bills"] = out.loc[party_idx, "settled_bills"].fillna(0)

    out["risk_score"] = np.nan
    band = pd.Series("", index=idx, dtype="object")
    if len(cust):
        severity = (wdo.reindex(cust) / 90).clip(0, 1)                      # amount-weighted days overdue
        n_set = out.loc[cust, "settled_bills"].astype(float).fillna(0)
        habit = (out.loc[cust, "avg_pay_delay_days"].astype(float).fillna(0).clip(lower=0) / 45).clip(0, 1) * (n_set / 3).clip(0, 1)
        depth = (out.loc[cust, "max_days_overdue"].astype(float).fillna(0) / 120).clip(0, 1)
        conc = (out.loc[cust, "share_of_billing"].astype(float).fillna(0) / 0.25).clip(0, 1)
        risk = (100 * (0.40 * severity + 0.30 * habit + 0.20 * depth + 0.10 * conc)).round(1)
        out.loc[cust, "risk_score"] = risk
        band.loc[cust] = np.select([risk < 25, risk < 50, risk < 75], ["Low", "Medium", "High"], default="Critical")
    out["risk_band"] = band
    return out.reset_index()


# ============================================================================ anomaly detection
def _first_digit(x: pd.Series) -> pd.Series:
    x = x[x >= 1].astype(float)
    return (x / np.power(10.0, np.floor(np.log10(x)))).astype(int).clip(1, 9)


def benford_table(amounts: pd.Series, scope: str) -> tuple[pd.DataFrame, bool]:
    d = _first_digit(amounts)
    n = len(d)
    counts = d.value_counts().reindex(range(1, 10), fill_value=0).values
    actual = counts / n if n else np.zeros(9)
    mad = float(np.abs(actual - BENFORD).mean()) if n else 0.0
    chi2 = float(n * (((actual - BENFORD) ** 2) / BENFORD).sum()) if n else 0.0
    if n < MIN_BENFORD_N:
        verdict, bad = f"Insufficient data (<{MIN_BENFORD_N})", False
    elif chi2 > CHI2_P01_DF8:
        verdict, bad = "Non-conforming (p<0.01)", True
    else:
        verdict, bad = "Conforming", False
    t = pd.DataFrame({"scope": scope, "digit": range(1, 10), "expected_pct": BENFORD * 100, "actual_pct": actual * 100,
                      "count": counts, "sample_size": n, "mad": mad, "conformity": verdict})
    return t, bad


def detect_anomalies(fv: pd.DataFrame, threshold: int = 25, lines: pd.DataFrame | None = None) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, list[str]]:
    fv = fv.copy()
    n = len(fv)
    for c in ("is_duplicate_suspect", "is_outlier", "is_undocumented", "is_round_amount", "is_sunday_cash", "is_benford_party"):
        fv[c] = 0
    reasons: dict[int, list[str]] = {}

    def note(idx, text):
        for i in idx:
            reasons.setdefault(i, []).append(text)

    if n:
        # --- 1. duplicate suspects (same class/party/amount within 3 days, different voucher number)
        cand = fv[fv["voucher_class"].isin(["Sales", "Purchase", "Receipt", "Payment", "Credit Note", "Debit Note"])
                  & (fv["party"] != "") & (fv["total_amount"] >= 1000)].copy()
        if len(cand):
            cand["_amt"] = cand["total_amount"].round(2)
            cand = cand.sort_values(["voucher_class", "party", "_amt", "date", "voucher_number"])
            grp = cand.groupby(["voucher_class", "party", "_amt"])
            prev_d, prev_n = grp["date"].shift(), grp["voucher_number"].shift()
            dup = ((cand["date"] - prev_d).dt.days <= 3) & prev_n.notna() & (prev_n != cand["voucher_number"])
            fv.loc[cand.index[dup], "is_duplicate_suspect"] = 1
            for i, pn in zip(cand.index[dup], prev_n[dup]):
                note([i], f"Possible duplicate of {pn}")

        # --- 2. amount outliers vs the party's own history (robust z-score on log amounts)
        inv = fv[fv["voucher_class"].isin(["Sales", "Purchase"]) & (fv["total_amount"] > 0)].copy()
        if len(inv):
            inv["lg"] = np.log(inv["total_amount"])
            inv["_n"] = inv.groupby(["voucher_class", "party"])["lg"].transform("size")
            med_p = inv.groupby(["voucher_class", "party"])["lg"].transform("median")
            mad_p = (inv["lg"] - med_p).abs().groupby([inv["voucher_class"], inv["party"]]).transform("median")
            med_c = inv.groupby("voucher_class")["lg"].transform("median")
            mad_c = (inv["lg"] - med_c).abs().groupby(inv["voucher_class"]).transform("median")
            use_p = inv["_n"] >= 8
            med = np.where(use_p, med_p, med_c)
            mad = np.maximum(np.where(use_p, mad_p, mad_c), 0.15)
            z = 0.6745 * (inv["lg"] - med) / mad
            hit = (z > 3.5) & ((inv["lg"] - med) >= np.log(3))
            fv.loc[inv.index[hit], "is_outlier"] = 1
            for i, ratio in zip(inv.index[hit], np.exp((inv["lg"] - med)[hit])):
                note([i], f"Amount is {ratio:.0f}x the typical value")

        # --- 2b. item-level price outliers: a line priced far away from that item's usual rate (decimal slips, wrong unit)
        if lines is not None and len(lines):
            L = lines[lines["voucher_class"].isin(["Sales", "Purchase"]) & (lines["rate"] > 0) & (lines["item"] != "")].copy()
            if len(L):
                grp = L.groupby(["item", "voucher_class"])["rate"]
                L["_med"], L["_n"] = grp.transform("median"), grp.transform("size")
                L["_ratio"] = L["rate"] / L["_med"]
                hit = L[(L["_n"] >= 5) & ((L["_ratio"] >= 2.5) | (L["_ratio"] <= 0.4))]
                if len(hit):
                    first = hit.groupby("voucher_key").first()
                    pos = fv.reset_index().set_index("voucher_key")["index"]
                    for key, r in first.iterrows():
                        if key in pos.index:
                            i = pos[key]
                            fv.loc[i, "is_outlier"] = 1
                            note([i], f"{r['item']} priced at {r['rate']:,.2f} vs usual {r['_med']:,.2f} ({r['_ratio']:.1f}x)")

        # --- 3-5. documentation / round-number / Sunday cash movements
        cash = fv["voucher_class"].isin(["Payment", "Journal"])
        und = cash & (fv["narration"].str.strip() == "") & (fv["total_amount"] >= 25000)
        fv.loc[und, "is_undocumented"] = 1
        note(fv.index[und], "No narration on a large payment/journal")
        rnd = fv["voucher_class"].isin(["Payment", "Journal", "Receipt"]) & (fv["total_amount"] >= 100000) & \
            (np.isclose(fv["total_amount"] % 50000, 0) | np.isclose(fv["total_amount"] % 50000, 50000))
        fv.loc[rnd, "is_round_amount"] = 1
        note(fv.index[rnd], "Round-figure amount")
        sun = cash & (fv["date"].dt.dayofweek == 6) & (fv["total_amount"] >= 10000)
        fv.loc[sun, "is_sunday_cash"] = 1
        note(fv.index[sun], "Cash movement posted on a Sunday")

    # --- 6. Benford first-digit test (company level + parties with enough invoices)
    tables, flagged_parties = [], []
    base = fv[fv["voucher_class"].isin(["Sales", "Purchase"]) & (fv["total_amount"] >= 1)] if n else fv
    for cls in ("Sales", "Purchase"):
        sub = base[base["voucher_class"] == cls] if n else base
        if len(sub):
            t, _ = benford_table(sub["total_amount"], f"Company - {cls}")
            tables.append(t)
    if n and len(base):
        for (cls, party), sub in base[base["party"] != ""].groupby(["voucher_class", "party"]):
            if len(sub) >= MIN_BENFORD_N:
                t, bad = benford_table(sub["total_amount"], f"{party} ({cls})")
                if bad:
                    flagged_parties.append(party)
                    tables.append(t)
                    fv.loc[sub.index, "is_benford_party"] = 1
                    note(sub.index, "Party's invoice amounts fail Benford's law")
    benford = pd.concat(tables, ignore_index=True) if tables else pd.DataFrame(
        columns=["scope", "digit", "expected_pct", "actual_pct", "count", "sample_size", "mad", "conformity"])

    fv["anomaly_score"] = np.minimum(100, fv["is_duplicate_suspect"] * 40 + fv["is_outlier"] * 30 + fv["is_undocumented"] * 20
                                     + fv["is_round_amount"] * 10 + fv["is_sunday_cash"] * 5 + fv["is_benford_party"] * 10)
    fv["anomaly_reasons"] = [" | ".join(reasons.get(i, [])) for i in fv.index]
    fv["is_flagged"] = (fv["anomaly_score"] >= threshold).astype(int)
    return fv, benford, number_gaps(fv), flagged_parties


def number_gaps(fv: pd.DataFrame) -> pd.DataFrame:
    cols = ["voucher_type", "series_prefix", "missing_from", "missing_to", "missing_count", "prev_voucher_number",
            "next_voucher_number", "prev_date", "next_date"]
    rows = []
    if len(fv):
        x = fv[["voucher_type", "voucher_number", "date"]].copy()
        m = x["voucher_number"].str.extract(r"^(.*?)(\d+)$")
        x["prefix"], x["num"] = m[0], pd.to_numeric(m[1], errors="coerce")
        x = x.dropna(subset=["num"])
        for (vt, pre), g in x.groupby(["voucher_type", "prefix"]):
            g = g.drop_duplicates("num").sort_values("num")
            if len(g) < 10:
                continue
            nums, nn, dd = g["num"].astype(int).values, g["voucher_number"].values, g["date"].values
            for a in np.nonzero(np.diff(nums) > 1)[0]:
                miss = nums[a + 1] - nums[a] - 1
                if miss <= 100:
                    rows.append([vt, pre, nums[a] + 1, nums[a + 1] - 1, miss, nn[a], nn[a + 1], pd.Timestamp(dd[a]), pd.Timestamp(dd[a + 1])])
    return pd.DataFrame(rows, columns=cols)


# ============================================================================ cash-flow forecast
def forecast(bills: pd.DataFrame, as_of: pd.Timestamp, weeks: int, opening_cash: float, opex_week: float) -> pd.DataFrame:
    rows, cash = [], float(opening_cash)
    op = bills[bills["status"] == "Open"] if len(bills) else bills
    for w in range(weeks):
        s, e = as_of + pd.Timedelta(days=7 * w), as_of + pd.Timedelta(days=7 * w + 6)
        if len(op):
            rec, pay = op[op["direction"] == "Receivable"], op[op["direction"] == "Payable"]
            in_week = (rec["expected_date"] >= s) & (rec["expected_date"] <= e)
            contractual = rec[(rec["due_date"] <= e) & ((rec["due_date"] >= s) | (w == 0))]
            pay_in = (pay["expected_date"] >= s) & (pay["expected_date"] <= e)
            exp_in, con_in, out_p = rec.loc[in_week, "expected_amount"].sum(), contractual["outstanding"].sum(), pay.loc[pay_in, "outstanding"].sum()
        else:
            exp_in = con_in = out_p = 0.0
        net = exp_in - out_p - opex_week
        cash += net
        rows.append([w + 1, s, e, con_in, exp_in, out_p, opex_week, net, cash])
    return pd.DataFrame(rows, columns=["week_no", "week_start", "week_end", "contractual_inflow", "expected_inflow",
                                       "payables_outflow", "opex_outflow", "net_cash", "projected_cash"])


# ============================================================================ health index
def _lin(x, lo, hi):  # 0 at lo, 100 at hi
    return float(np.clip((x - lo) / (hi - lo), 0, 1) * 100)


def health(bills: pd.DataFrame, fv: pd.DataFrame, entries: pd.DataFrame, ledger: pd.DataFrame, dim_party: pd.DataFrame,
           as_of: pd.Timestamp) -> pd.DataFrame:
    rows = []
    rec = bills[(bills["direction"] == "Receivable") & (bills["status"] == "Open")] if len(bills) else bills
    pay = bills[(bills["direction"] == "Payable") & (bills["status"] == "Open")] if len(bills) else bills
    rec_total = float(rec["outstanding"].sum()) if len(rec) else 0.0
    rec_over = float(rec.loc[rec["days_overdue"] > 0, "outstanding"].sum()) if len(rec) else 0.0
    rec_90 = float(rec.loc[rec["days_overdue"] > 90, "outstanding"].sum()) if len(rec) else 0.0
    over_ratio = rec_over / rec_total if rec_total > 0 else 0.0
    rows.append(["Receivable quality", 100 * (1 - over_ratio), 25, over_ratio * 100, "% of receivables overdue",
                 f"{inr(rec_over)} of {inr(rec_total)} is past due; {inr(rec_90)} is over 90 days late"])

    w90 = fv[(fv["date"] > as_of - pd.Timedelta(days=90)) & (fv["date"] <= as_of)]
    billed90 = w90.loc[w90["voucher_class"] == "Sales", "total_amount"].sum() - w90.loc[w90["voucher_class"] == "Credit Note", "total_amount"].sum()
    dso = rec_total / billed90 * 90 if billed90 > 0 else 0.0
    rows.append(["Collection efficiency", _lin(120 - dso, 0, 90), 20, dso, "DSO (days)",
                 f"Customers take about {dso:.0f} days to pay on a trailing-90-day billing basis (30 days = full marks)"])

    cash = float(-ledger.loc[ledger["party_type"].isin(["Bank", "Cash"]), "closing_balance"].sum())
    rec_good = rec_total - rec_90
    pay_total = float(pay["outstanding"].sum()) if len(pay) else 0.0
    quick = (cash + rec_good) / pay_total if pay_total > 0 else 3.0
    rows.append(["Liquidity", _lin(quick, 0.5, 2.0), 20, quick, "Quick ratio (x)",
                 f"Cash {inr(cash)} + collectible receivables {inr(rec_good)} vs payables {inr(pay_total)}"])

    w12 = entries[(entries["date"] > as_of - pd.Timedelta(days=365)) & (entries["date"] <= as_of)]
    pl = w12[w12["pnl_head"] != ""]
    revenue = pl.loc[pl["pnl_head"] == "Revenue", "amount"].sum()
    net_profit = pl["amount"].sum()
    margin = net_profit / revenue if revenue > 0 else 0.0
    rows.append(["Profitability", float(np.clip(50 + 500 * margin, 0, 100)), 15, margin * 100, "Net margin %",
                 f"Trailing-12-month revenue {inr(revenue)}, net result {inr(net_profit)} (before stock valuation adjustments)"])

    cust = dim_party[(dim_party["party_type"] == "Customer") & (dim_party["billing_12m"].astype(float) > 0)] if len(dim_party) else dim_party
    top5 = float(cust["billing_12m"].astype(float).nlargest(5).sum() / cust["billing_12m"].astype(float).sum()) if len(cust) and cust["billing_12m"].astype(float).sum() > 0 else 0.0
    rows.append(["Customer concentration", _lin(0.9 - top5, 0, 0.6), 10, top5 * 100, "Top-5 customer share %",
                 f"Top 5 customers account for {top5 * 100:.0f}% of trailing-12-month billing (<=30% = full marks)"])

    v12 = fv[(fv["date"] > as_of - pd.Timedelta(days=365)) & (fv["date"] <= as_of)]
    flag_ratio = float(v12["is_flagged"].mean()) if len(v12) else 0.0
    rows.append(["Books hygiene", float(np.clip(100 * (1 - flag_ratio * 10), 0, 100)), 10, flag_ratio * 100, "% vouchers flagged",
                 f"{int(v12['is_flagged'].sum()) if len(v12) else 0} of {len(v12)} vouchers in the last 12 months need review"])
    h = pd.DataFrame(rows, columns=["component", "score", "weight", "raw_value", "raw_label", "detail"])
    return h


# ============================================================================ findings (auto-written narrative)
def findings(dim_party: pd.DataFrame, fv: pd.DataFrame, bills: pd.DataFrame, fc: pd.DataFrame, gaps: pd.DataFrame,
             benford: pd.DataFrame, items: pd.DataFrame, health_df: pd.DataFrame, as_of: pd.Timestamp, dq: pd.DataFrame) -> pd.DataFrame:
    out: list[list] = []
    sev_sort = {"High": 1, "Medium": 2, "Low": 3, "Info": 4}

    def add(cat, sev, title, detail, entity="", amount=0.0, ref=pd.NaT):
        out.append([cat, sev, sev_sort[sev], title, detail, entity, float(amount), ref])

    cust = dim_party[dim_party["party_type"] == "Customer"] if len(dim_party) else dim_party
    # receivables risk
    if len(cust):
        risky = cust[cust["risk_band"].isin(["High", "Critical"]) & (cust["overdue_amount"].astype(float) > 0)].sort_values("overdue_amount", ascending=False).head(8)
        for _, r in risky.iterrows():
            d = r["avg_pay_delay_days"]
            hist = f", and historically pays {d:.0f} days late" if pd.notna(d) and d > 0 else ""
            add("Receivables", "High" if r["risk_band"] == "Critical" else "Medium", f"{r['ledger']} is a {r['risk_band'].lower()}-risk debtor",
                f"{inr(r['overdue_amount'])} is overdue (oldest {int(r['max_days_overdue'])} days past due){hist}. Risk score {r['risk_score']:.0f}/100.",
                r["ledger"], r["overdue_amount"])
        top = cust.sort_values("share_of_billing", ascending=False).head(1)
        if len(top) and pd.notna(top.iloc[0]["share_of_billing"]) and top.iloc[0]["share_of_billing"] > 0.20:
            t = top.iloc[0]
            add("Concentration", "Medium", f"{t['ledger']} drives {t['share_of_billing'] * 100:.0f}% of billing",
                f"Trailing-12-month billing of {inr(t['billing_12m'])}. Losing or delaying this one customer would hit cash flow hard.",
                t["ledger"], t["billing_12m"])
        lapsing = cust[cust["customer_segment"].isin(["At Risk", "Lost"])].sort_values("billing_total", ascending=False).head(6)
        for _, r in lapsing.iterrows():
            gap = f" (they normally order every {r['median_gap_days']:.0f} days)" if pd.notna(r["median_gap_days"]) else ""
            add("Customers", "Medium" if r["customer_segment"] == "At Risk" else "Low", f"{r['ledger']} has gone quiet",
                f"No invoice for {int(r['days_since_last_invoice'])} days{gap}. Lifetime billing {inr(r['billing_total'])}. Segment: {r['customer_segment']}.",
                r["ledger"], r["billing_total"], r["last_invoice_date"])
    # audit flags
    if len(fv):
        for _, r in fv[fv["is_duplicate_suspect"] == 1].sort_values("total_amount", ascending=False).head(6).iterrows():
            add("Audit", "High", f"Possible duplicate: {r['voucher_number']}", f"{r['voucher_class']} to {r['party']} for {inr(r['total_amount'])} on "
                f"{r['date']:%d-%b-%Y}. {r['anomaly_reasons']}.", r["party"], r["total_amount"], r["date"])
        for _, r in fv[fv["is_outlier"] == 1].sort_values("total_amount", ascending=False).head(5).iterrows():
            add("Audit", "Medium", f"Unusually large {r['voucher_class'].lower()}: {r['voucher_number']}",
                f"{inr(r['total_amount'])} for {r['party']} on {r['date']:%d-%b-%Y}. {r['anomaly_reasons']}.", r["party"], r["total_amount"], r["date"])
        sus = fv[(fv["is_undocumented"] == 1) & ((fv["is_round_amount"] == 1) | (fv["is_sunday_cash"] == 1))].sort_values("total_amount", ascending=False).head(5)
        for _, r in sus.iterrows():
            add("Audit", "High", f"Undocumented payment {r['voucher_number']}", f"{inr(r['total_amount'])} on {r['date']:%d-%b-%Y} ({r['anomaly_reasons']}).",
                r["party"], r["total_amount"], r["date"])
    if len(benford):
        bad = benford[benford["conformity"].str.startswith("Non-conforming") & ~benford["scope"].str.startswith("Company")]
        for scope, g in bad.groupby("scope"):
            add("Audit", "Medium", f"Invoice amounts of {scope} fail Benford's law",
                f"First-digit pattern across {int(g['sample_size'].iloc[0])} invoices deviates significantly from natural distribution - "
                "check for amounts engineered to sit under approval limits.", scope)
    if len(gaps):
        by = gaps.groupby("voucher_type")["missing_count"].agg(["sum", "count"])
        for vt, r in by.iterrows():
            add("Audit", "Low", f"{int(r['sum'])} voucher numbers missing in {vt}", f"{int(r['count'])} gap(s) in the numbering series - "
                "cancelled or deleted vouchers an auditor will ask about. See the Number Gaps table.", vt, 0)
    # inventory
    if len(items):
        dead = items[items["stock_status"] == "Dead stock"]
        if len(dead):
            add("Inventory", "Medium", f"{len(dead)} item(s) with no sale in 90+ days", f"{inr(dead['closing_value'].sum())} of stock is sitting idle: "
                + ", ".join(dead.sort_values("closing_value", ascending=False)["item"].head(5)) + ".", "", dead["closing_value"].sum())
        neg = items[items["closing_qty"].astype(float) < 0]
        for _, r in neg.iterrows():
            add("Inventory", "Medium", f"Negative stock: {r['item']}", f"Closing quantity is {r['closing_qty']:.0f} {r['uom']} - sales were booked beyond purchases. "
                "Usually a wrong quantity/unit or a missing purchase entry.", r["item"], 0)
    # cash
    if len(fc):
        neg = fc[fc["projected_cash"] < 0]
        if len(neg):
            r = neg.iloc[0]
            add("Cash flow", "High", f"Projected cash shortfall in week {int(r['week_no'])}", f"On expected collections and due payables the balance turns negative "
                f"({inr(r['projected_cash'])}) in the week of {r['week_start']:%d-%b-%Y}.", "", r["projected_cash"], r["week_start"])
        else:
            add("Cash flow", "Info", "No cash shortfall projected", f"Projected cash stays positive for {len(fc)} weeks; lowest point {inr(fc['projected_cash'].min())}.",
                "", fc["projected_cash"].min())
    if len(dq):
        for _, r in dq[dq["status"] == "FAIL"].iterrows():
            add("Data quality", "High", r["check_name"], r["detail"])
    if len(health_df):
        sc = float((health_df["score"] * health_df["weight"]).sum() / health_df["weight"].sum())
        worst = health_df.sort_values("score").iloc[0]
        add("Health", "Info", f"Financial health index: {sc:.0f}/100", f"Weakest area: {worst['component']} ({worst['score']:.0f}/100). {worst['detail']}.")
    df = pd.DataFrame(out, columns=["category", "severity", "severity_sort", "title", "detail", "entity", "amount", "reference_date"])
    df = df.sort_values(["severity_sort", "amount"], ascending=[True, False], kind="stable").reset_index(drop=True)
    df.insert(0, "finding_id", np.arange(1, len(df) + 1))
    return df
