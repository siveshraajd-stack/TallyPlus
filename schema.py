"""Output data model.  The CSV writer, the Power Query (M) generator and the DAX validator all read this
one definition, so column names/types can never drift apart."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

T, I, M, F, D = "text", "int", "money", "float", "date"

SCHEMA: dict[str, list[tuple[str, str]]] = {
    "dim_date": [("date", D), ("year", I), ("quarter", I), ("month_no", I), ("month_name", T), ("year_month", T),
                 ("year_month_sort", I), ("fy", T), ("fy_start_year", I), ("fy_month_no", I), ("fy_quarter", T),
                 ("week_start", D), ("day_name", T), ("day_of_week", I), ("is_weekend", I), ("is_future", I)],
    "dim_company": [("company", T), ("books_from", D), ("data_from", D), ("data_to", D), ("as_of", D),
                    ("extracted_at", T), ("tallypulse_version", T), ("alter_id_master", I), ("alter_id_transaction", I),
                    ("voucher_count", I)],
    "dim_ledger": [("ledger", T), ("guid", T), ("parent_group", T), ("primary_group", T), ("group_path", T),
                   ("nature", T), ("pnl_head", T), ("party_type", T), ("state", T), ("gstin", T), ("pan", T),
                   ("credit_days", I), ("opening_balance", M), ("closing_balance", M),
                   ("billing_12m", M), ("billing_total", M), ("invoices_12m", I), ("first_invoice_date", D),
                   ("last_invoice_date", D), ("days_since_last_invoice", I), ("median_gap_days", F), ("lapse_ratio", F),
                   ("customer_segment", T), ("abc_class", T), ("share_of_billing", F), ("outstanding", M),
                   ("overdue_amount", M), ("max_days_overdue", I), ("avg_pay_delay_days", F), ("settled_bills", I),
                   ("risk_score", F), ("risk_band", T)],
    "dim_stock_item": [("item", T), ("guid", T), ("parent_group", T), ("category", T), ("uom", T), ("hsn_code", T),
                       ("gst_rate", F), ("opening_qty", F), ("closing_qty", F), ("closing_rate", M),
                       ("closing_value", M), ("sales_qty_90d", F), ("sales_value_12m", M), ("last_sale_date", D),
                       ("days_since_last_sale", I), ("days_of_cover", F), ("abc_class", T), ("stock_status", T)],
    "dim_voucher_type": [("voucher_type", T), ("parent_type", T), ("voucher_class", T), ("category", T)],
    "fact_voucher": [("voucher_key", T), ("date", D), ("voucher_type", T), ("voucher_class", T), ("voucher_number", T),
                     ("reference_number", T), ("party", T), ("narration", T), ("place_of_supply", T),
                     ("is_invoice", I), ("total_amount", M), ("entry_count", I), ("is_duplicate_suspect", I),
                     ("is_outlier", I), ("is_undocumented", I), ("is_round_amount", I), ("is_sunday_cash", I),
                     ("is_benford_party", I), ("anomaly_score", I), ("anomaly_reasons", T), ("is_flagged", I)],
    "fact_ledger_entry": [("voucher_key", T), ("date", D), ("voucher_type", T), ("voucher_class", T),
                          ("voucher_number", T), ("party", T), ("ledger", T), ("primary_group", T), ("pnl_head", T),
                          ("amount", M), ("debit", M), ("credit", M)],
    "fact_inventory": [("voucher_key", T), ("date", D), ("voucher_type", T), ("voucher_class", T),
                       ("voucher_number", T), ("party", T), ("item", T), ("godown", T), ("quantity", F), ("rate", M),
                       ("amount", M), ("sales_qty", F), ("sales_value", M), ("purchase_qty", F), ("purchase_value", M)],
    "fact_bill": [("bill_key", T), ("ledger", T), ("bill_name", T), ("direction", T), ("bill_date", D), ("due_date", D),
                  ("credit_days", I), ("original_amount", M), ("outstanding", M), ("status", T), ("age_days", I),
                  ("days_overdue", I), ("aging_bucket", T), ("aging_sort", I), ("last_settlement_date", D),
                  ("pay_delay_days", F), ("expected_date", D), ("collection_probability", F), ("expected_amount", M),
                  ("is_orphan", I)],
    "fact_cashflow_forecast": [("week_no", I), ("week_start", D), ("week_end", D), ("contractual_inflow", M),
                               ("expected_inflow", M), ("payables_outflow", M), ("opex_outflow", M), ("net_cash", M),
                               ("projected_cash", M)],
    "insight_findings": [("finding_id", I), ("category", T), ("severity", T), ("severity_sort", I), ("title", T),
                         ("detail", T), ("entity", T), ("amount", M), ("reference_date", D)],
    "insight_health": [("component", T), ("score", F), ("weight", F), ("raw_value", F), ("raw_label", T), ("detail", T)],
    "insight_benford": [("scope", T), ("digit", I), ("expected_pct", F), ("actual_pct", F), ("count", I),
                        ("sample_size", I), ("mad", F), ("conformity", T)],
    "insight_number_gaps": [("voucher_type", T), ("series_prefix", T), ("missing_from", I), ("missing_to", I),
                            ("missing_count", I), ("prev_voucher_number", T), ("next_voucher_number", T),
                            ("prev_date", D), ("next_date", D)],
    "dq_report": [("check_name", T), ("status", T), ("value", F), ("detail", T)],
}

# Star-schema relationships  (many side -> one side)
RELATIONSHIPS = [
    ("fact_ledger_entry", "date", "dim_date", "date"),
    ("fact_ledger_entry", "ledger", "dim_ledger", "ledger"),
    ("fact_inventory", "date", "dim_date", "date"),
    ("fact_inventory", "item", "dim_stock_item", "item"),
    ("fact_voucher", "date", "dim_date", "date"),
    ("fact_voucher", "voucher_type", "dim_voucher_type", "voucher_type"),
    ("fact_voucher", "party", "dim_ledger", "ledger"),
    ("fact_bill", "bill_date", "dim_date", "date"),
    ("fact_bill", "ledger", "dim_ledger", "ledger"),
    ("fact_cashflow_forecast", "week_start", "dim_date", "date"),
]


def conform(df: pd.DataFrame, table: str) -> pd.DataFrame:
    spec = SCHEMA[table]
    missing = [c for c, _ in spec if c not in df.columns]
    if missing:
        raise KeyError(f"{table}: missing columns {missing}")
    out = pd.DataFrame(index=df.index)
    for col, typ in spec:
        s = df[col]
        if typ == T:
            out[col] = s.fillna("").astype(str)
        elif typ == I:
            out[col] = pd.to_numeric(s, errors="coerce").round().astype("Int64")
        elif typ == M:
            out[col] = pd.to_numeric(s, errors="coerce").astype(float).round(2)
        elif typ == F:
            out[col] = pd.to_numeric(s, errors="coerce").astype(float).round(4)
        else:
            out[col] = pd.to_datetime(s, errors="coerce")
    return out.reset_index(drop=True)


def write_csv(df: pd.DataFrame, table: str, folder: Path) -> Path:
    out = conform(df, table)
    for col, typ in SCHEMA[table]:
        if typ == D:
            out[col] = out[col].dt.strftime("%Y-%m-%d")
    path = Path(folder) / f"{table}.csv"
    out.to_csv(path, index=False, encoding="utf-8", lineterminator="\r\n")
    return path


def m_type(t: str) -> str:
    return {T: "type text", I: "Int64.Type", M: "Currency.Type", F: "type number", D: "type date"}[t]
