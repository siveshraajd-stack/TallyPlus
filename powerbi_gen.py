"""Generates everything you need inside Power BI Desktop: M loaders, DAX measures, theme, setup guide."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .schema import RELATIONSHIPS, SCHEMA, m_type

DAX = r'''// =====================================================================================
//  TallyPulse - DAX measures
//  Create an empty table first:  Home > Enter Data > name it "_Measures" > Load.
//  Then add each measure below with  Modeling > New measure  (or paste into Tabular Editor / TMDL view).
//  Sign convention in the data: debit = negative, credit = positive.
// =====================================================================================

// ------------------------------------------------------------------ 0. Helpers
As Of Date = MAX ( dim_company[as_of] )

Data Freshness = "Books as of " & FORMAT ( [As Of Date], "DD-MMM-YYYY" ) & "  |  extracted " & MAX ( dim_company[extracted_at] )

// ------------------------------------------------------------------ 1. Profit & Loss (from ledger entries)
Revenue = CALCULATE ( SUM ( fact_ledger_entry[amount] ), fact_ledger_entry[pnl_head] = "Revenue" )

Direct Income = CALCULATE ( SUM ( fact_ledger_entry[amount] ), fact_ledger_entry[pnl_head] = "Direct Income" )

COGS = - CALCULATE ( SUM ( fact_ledger_entry[amount] ), fact_ledger_entry[pnl_head] = "COGS" )

Gross Profit = [Revenue] + [Direct Income] - [COGS]

Gross Margin % = DIVIDE ( [Gross Profit], [Revenue] )

Operating Expenses = - CALCULATE ( SUM ( fact_ledger_entry[amount] ), fact_ledger_entry[pnl_head] = "Opex" )

Other Income = CALCULATE ( SUM ( fact_ledger_entry[amount] ), fact_ledger_entry[pnl_head] = "Other Income" )

Net Profit = [Gross Profit] - [Operating Expenses] + [Other Income]

Net Margin % = DIVIDE ( [Net Profit], [Revenue] )

// ------------------------------------------------------------------ 2. Time intelligence (Indian financial year Apr-Mar)
Revenue LY = CALCULATE ( [Revenue], SAMEPERIODLASTYEAR ( dim_date[date] ) )

Revenue YoY % = DIVIDE ( [Revenue] - [Revenue LY], [Revenue LY] )

Revenue FYTD = TOTALYTD ( [Revenue], dim_date[date], "3/31" )

Revenue L12M =
CALCULATE (
    [Revenue],
    FILTER ( ALL ( dim_date ), dim_date[date] > EDATE ( [As Of Date], -12 ) && dim_date[date] <= [As Of Date] )
)

Net Profit FYTD = TOTALYTD ( [Net Profit], dim_date[date], "3/31" )

// ------------------------------------------------------------------ 3. Billing (voucher totals, include GST)
Gross Billing = CALCULATE ( SUM ( fact_voucher[total_amount] ), fact_voucher[voucher_class] = "Sales" )

Credit Notes = CALCULATE ( SUM ( fact_voucher[total_amount] ), fact_voucher[voucher_class] = "Credit Note" )

Net Billing = [Gross Billing] - [Credit Notes]

Invoice Count = CALCULATE ( COUNTROWS ( fact_voucher ), fact_voucher[voucher_class] = "Sales" )

Average Invoice Value = DIVIDE ( [Gross Billing], [Invoice Count] )

Purchases Billed =
CALCULATE ( SUM ( fact_voucher[total_amount] ), fact_voucher[voucher_class] = "Purchase" )
    - CALCULATE ( SUM ( fact_voucher[total_amount] ), fact_voucher[voucher_class] = "Debit Note" )

// ------------------------------------------------------------------ 4. Receivables & payables (bill-wise)
Receivables Outstanding =
CALCULATE ( SUM ( fact_bill[outstanding] ), fact_bill[direction] = "Receivable", fact_bill[status] = "Open" )

Receivables Overdue =
CALCULATE ( SUM ( fact_bill[outstanding] ), fact_bill[direction] = "Receivable", fact_bill[status] = "Open", fact_bill[days_overdue] > 0 )

Overdue % = DIVIDE ( [Receivables Overdue], [Receivables Outstanding] )

Unapplied Customer Credits =
- CALCULATE ( SUM ( fact_bill[outstanding] ), fact_bill[direction] = "Receivable", fact_bill[status] = "Credit/Advance" )

Payables Outstanding =
CALCULATE ( SUM ( fact_bill[outstanding] ), fact_bill[direction] = "Payable", fact_bill[status] = "Open" )

Payables Overdue =
CALCULATE ( SUM ( fact_bill[outstanding] ), fact_bill[direction] = "Payable", fact_bill[status] = "Open", fact_bill[days_overdue] > 0 )

DSO (days) =
VAR Billed90 =
    CALCULATE (
        [Net Billing],
        FILTER ( ALL ( dim_date ), dim_date[date] > [As Of Date] - 90 && dim_date[date] <= [As Of Date] )
    )
RETURN
    DIVIDE ( [Receivables Outstanding], Billed90 ) * 90

Expected Collections = CALCULATE ( SUM ( fact_bill[expected_amount] ), fact_bill[direction] = "Receivable" )

Collection Risk Amount = [Receivables Outstanding] - [Expected Collections]

Avg Customer Pay Delay (days) =
CALCULATE ( AVERAGE ( dim_ledger[avg_pay_delay_days] ), dim_ledger[party_type] = "Customer" )

// ------------------------------------------------------------------ 5. 13-week cash forecast
Forecast Expected Inflow = SUM ( fact_cashflow_forecast[expected_inflow] )

Forecast Payables Outflow = SUM ( fact_cashflow_forecast[payables_outflow] )

Forecast Opex Outflow = SUM ( fact_cashflow_forecast[opex_outflow] )

Projected Cash = SUM ( fact_cashflow_forecast[projected_cash] )

Lowest Projected Cash = MIN ( fact_cashflow_forecast[projected_cash] )

Cash Runway Status =
IF ( [Lowest Projected Cash] < 0, "Shortfall projected", "Cash positive" )

// ------------------------------------------------------------------ 6. Customers
Active Customers (12M) =
CALCULATE ( COUNTROWS ( dim_ledger ), dim_ledger[party_type] = "Customer", dim_ledger[invoices_12m] > 0 )

Customers At Risk or Lost =
CALCULATE ( COUNTROWS ( dim_ledger ), dim_ledger[customer_segment] IN { "At Risk", "Lost" } )

High Risk Debtors =
CALCULATE ( COUNTROWS ( dim_ledger ), dim_ledger[risk_band] IN { "High", "Critical" } )

Top 5 Customer Share =
VAR Customers = FILTER ( ALL ( dim_ledger ), dim_ledger[party_type] = "Customer" )
VAR Top5 = TOPN ( 5, Customers, dim_ledger[billing_12m], DESC )
RETURN
    DIVIDE ( SUMX ( Top5, dim_ledger[billing_12m] ), SUMX ( Customers, dim_ledger[billing_12m] ) )

// ------------------------------------------------------------------ 7. Inventory
Stock Value = SUM ( dim_stock_item[closing_value] )

Dead Stock Value = CALCULATE ( SUM ( dim_stock_item[closing_value] ), dim_stock_item[stock_status] = "Dead stock" )

Dead Stock % = DIVIDE ( [Dead Stock Value], [Stock Value] )

Qty Sold = SUM ( fact_inventory[sales_qty] )

Item Sales Value = SUM ( fact_inventory[sales_value] )

Avg Selling Rate = DIVIDE ( [Item Sales Value], [Qty Sold] )

Avg Purchase Rate = DIVIDE ( SUM ( fact_inventory[purchase_value] ), SUM ( fact_inventory[purchase_qty] ) )

Unit Margin % = DIVIDE ( [Avg Selling Rate] - [Avg Purchase Rate], [Avg Selling Rate] )

// ------------------------------------------------------------------ 8. Audit & data quality
Flagged Vouchers = CALCULATE ( COUNTROWS ( fact_voucher ), fact_voucher[is_flagged] = 1 )

Flagged Value = CALCULATE ( SUM ( fact_voucher[total_amount] ), fact_voucher[is_flagged] = 1 )

Flagged % = DIVIDE ( [Flagged Vouchers], COUNTROWS ( fact_voucher ) )

Duplicate Suspects = CALCULATE ( COUNTROWS ( fact_voucher ), fact_voucher[is_duplicate_suspect] = 1 )

Missing Voucher Numbers = SUM ( insight_number_gaps[missing_count] )

Failed Data Checks = CALCULATE ( COUNTROWS ( dq_report ), dq_report[status] = "FAIL" )

// ------------------------------------------------------------------ 9. Financial Health Index (0-100)
Health Index =
DIVIDE ( SUMX ( insight_health, insight_health[score] * insight_health[weight] ), SUM ( insight_health[weight] ) )

Health Band =
SWITCH ( TRUE (), [Health Index] >= 75, "Healthy", [Health Index] >= 50, "Watch", "At risk" )

High Severity Findings = CALCULATE ( COUNTROWS ( insight_findings ), insight_findings[severity] = "High" )

// ------------------------------------------------------------------ Number formats (optional)
// Indian digit grouping for a measure's Format string:
//   [>=10000000]"₹"##\,##\,##\,##0;[>=100000]"₹"##\,##\,##0;"₹"##,##0
'''

THEME = {
    "name": "TallyPulse",
    "dataColors": ["#0F766E", "#F59E0B", "#2563EB", "#DC2626", "#7C3AED", "#059669", "#DB2777", "#64748B"],
    "background": "#FFFFFF", "foreground": "#1F2937", "tableAccent": "#0F766E",
    "good": "#15803D", "neutral": "#B45309", "bad": "#B91C1C",
    "maximum": "#0F766E", "center": "#F59E0B", "minimum": "#E5E7EB",
}


def m_query(table: str) -> str:
    spec = SCHEMA[table]
    nontext = [c for c, t in spec if t != "text"]
    typed = ", ".join(f'{{"{c}", {m_type(t)}}}' for c, t in spec)
    repl = ", ".join(f'"{c}"' for c in nontext)
    return (
        f"// {table}  (generated by TallyPulse - paste into Advanced Editor of a Blank Query named \"{table}\")\n"
        "let\n"
        f'    Source  = Csv.Document(File.Contents(Text.TrimEnd(DataFolder, "\\") & "\\{table}.csv"), '
        "[Delimiter = \",\", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),\n"
        "    Headers = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),\n"
        f'    NoBlanks = Table.ReplaceValue(Headers, "", null, Replacer.ReplaceValue, {{{repl}}}),\n'
        f'    Typed   = Table.TransformColumnTypes(NoBlanks, {{{typed}}}, "en-US")\n'
        "in\n"
        "    Typed\n")


def dax_references() -> list[tuple[str, str]]:
    """(table, column) pairs referenced by the DAX file - used by tests to guarantee they exist."""
    return re.findall(r"\b([a-z]+_[a-z_]+)\[([a-z0-9_]+)\]", DAX)


def setup_md() -> str:
    rel = "\n".join(f"| {a}[{ac}] | {b}[{bc}] | Many to one (*:1), single direction |" for a, ac, b, bc in RELATIONSHIPS)
    tables = "\n".join(f"| `{t}` | {len(c)} |" for t, c in SCHEMA.items())
    return f"""# Power BI setup (about 10 minutes)

## 1. Load the data - pick ONE path

**Path A - fastest (Excel workbook, all tables in one go)**
1. Run the pipeline (`run.bat`). It writes `output\\TallyPulse_Model.xlsx`.
2. Power BI Desktop > *Get data* > *Excel workbook* > pick that file.
3. In the Navigator tick **every sheet** (use the checkbox at the very top to select all) > *Load*.
4. Power BI promotes headers and detects types automatically (dates, whole numbers, decimals).

**Path B - strict types, refresh-friendly (CSV + generated Power Query)**
1. *Home > Transform data > Manage parameters > New parameter*: name `DataFolder`, type Text, value = full path of the `output` folder
   (or paste `queries\\DataFolder.m` into a Blank Query).
2. For each file in `powerbi\\queries\\` create *New source > Blank query*, open *Advanced editor*, paste the file content,
   and name the query exactly like the file (`fact_bill`, `dim_ledger`, ...).
3. *Close & apply*.

To refresh later: run `run.bat` again, then **Refresh** in Power BI. Nothing else changes.

## 2. Mark the date table
Select `dim_date` > *Table tools > Mark as date table* > column `date`.
Sort `month_name` by `fy_month_no`, `fy` by `fy_start_year`, `fact_bill[aging_bucket]` by `fact_bill[aging_sort]`,
`insight_findings[severity]` by `severity_sort`.

## 3. Relationships (Model view)
Power BI may auto-detect some of these. Make sure exactly these exist, all single-direction (dimension filters fact):

| From (many) | To (one) | Type |
|---|---|---|
{rel}

Leave `dim_company`, `dq_report` and the `insight_*` tables **unrelated** (they are standalone).

## 4. Measures
Create an empty table `_Measures` (*Enter data*), then add the measures from `measures.dax`.
Optional: *View > Themes > Browse for themes* > `theme.json`.

## 5. Suggested report pages

| Page | Visuals |
|---|---|
| **Command Centre** | Cards: Revenue FYTD, Net Profit FYTD, Receivables Outstanding, DSO (days), Health Index (gauge, target 75). Line: Revenue vs Revenue LY by `dim_date[month_name]`. Table: `insight_findings` (severity, title, detail) sorted by severity. |
| **Cash & Receivables** | Stacked column: `fact_bill[aging_bucket]` x Receivables Outstanding. Line+columns: `fact_cashflow_forecast[week_start]` with Projected Cash (line), Forecast Expected Inflow and Forecast Payables Outflow (columns). Table: debtors with `risk_band`, `overdue_amount`, `avg_pay_delay_days`. Card: Cash Runway Status. |
| **Customers** | Scatter: x = `dim_ledger[days_since_last_invoice]`, y = `billing_12m`, size = `outstanding`, legend = `customer_segment`. Donut: Active customers by segment. Pareto: billing by customer with `abc_class` legend. |
| **Inventory** | Table: items with `stock_status`, `days_of_cover`, `closing_value`. Cards: Stock Value, Dead Stock Value, Dead Stock %. Bar: Item Sales Value by `abc_class`. |
| **Audit Radar** | Cards: Flagged Vouchers, Duplicate Suspects, Missing Voucher Numbers, Failed Data Checks. Table: `fact_voucher` filtered `is_flagged = 1` (number, party, total_amount, anomaly_reasons). Clustered column: `insight_benford[digit]` with expected_pct vs actual_pct (slicer on `scope`). Table: `insight_number_gaps`. |

## 6. Model summary
| Table | Columns |
|---|---|
{tables}
"""


def write_assets(folder: str | Path) -> list[Path]:
    root = Path(folder)
    qdir = root / "queries"
    qdir.mkdir(parents=True, exist_ok=True)
    written = []
    p = qdir / "DataFolder.m"
    p.write_text('"C:\\TallyPulse\\output" meta [IsParameterQuery = true, Type = "Text", IsParameterQueryRequired = true]\n', encoding="utf-8")
    written.append(p)
    for t in SCHEMA:
        p = qdir / f"{t}.m"
        p.write_text(m_query(t), encoding="utf-8")
        written.append(p)
    for name, content in (("measures.dax", DAX), ("theme.json", json.dumps(THEME, indent=2)), ("SETUP.md", setup_md())):
        p = root / name
        p.write_text(content, encoding="utf-8")
        written.append(p)
    return written
