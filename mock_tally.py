"""A tiny fake Tally XML server + a synthetic company, used for `demo` mode and the test-suite.

It answers the very same TDL requests the real extractor sends (UTF-16 over HTTP, F01..Fnn tagged rows),
so the whole pipeline can be exercised without Tally installed.  The synthetic books deliberately contain
slow payers, a lapsed customer, a concentration risk, duplicate invoices, outliers, numbering gaps and a
Benford-violating customer so every insight in the model has something to find.
"""
from __future__ import annotations

import html
import random
import re
import threading
from collections import defaultdict
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .tally_client import load_definitions

COMPANY = "Demo Electricals Pvt Ltd"
BOOKS_FROM = date(2025, 4, 1)
DATA_END = date(2026, 11, 28)

GROUPS = [  # name, parent, primary, is_revenue, deemed_positive, affects_gross_profit
    ("Capital Account", "", "Capital Account", 0, 0, 0), ("Current Assets", "", "Current Assets", 0, 1, 0),
    ("Current Liabilities", "", "Current Liabilities", 0, 0, 0), ("Direct Expenses", "", "Direct Expenses", 1, 1, 1),
    ("Direct Incomes", "", "Direct Incomes", 1, 0, 1), ("Fixed Assets", "", "Fixed Assets", 0, 1, 0),
    ("Indirect Expenses", "", "Indirect Expenses", 1, 1, 0), ("Indirect Incomes", "", "Indirect Incomes", 1, 0, 0),
    ("Loans (Liability)", "", "Loans (Liability)", 0, 0, 0), ("Purchase Accounts", "", "Purchase Accounts", 1, 1, 1),
    ("Sales Accounts", "", "Sales Accounts", 1, 0, 1),
    ("Bank Accounts", "Current Assets", "Current Assets", 0, 1, 0), ("Cash-in-Hand", "Current Assets", "Current Assets", 0, 1, 0),
    ("Stock-in-Hand", "Current Assets", "Current Assets", 0, 1, 0), ("Sundry Debtors", "Current Assets", "Current Assets", 0, 1, 0),
    ("Duties & Taxes", "Current Liabilities", "Current Liabilities", 0, 0, 0),
    ("Sundry Creditors", "Current Liabilities", "Current Liabilities", 0, 0, 0),
]
VOUCHER_TYPES = [("Sales", ""), ("Purchase", ""), ("Receipt", ""), ("Payment", ""), ("Journal", ""), ("Contra", ""),
                 ("Credit Note", ""), ("Debit Note", ""), ("GST Sales", "Sales")]

ITEMS = [  # name, uom, buy, sell, hsn, gst
    ("Copper Wire 2.5mm (Coil)", "Nos", 1850, 2290, "8544", 18), ("LED Panel 40W", "Nos", 420, 610, "9405", 12),
    ("MCB 32A", "Nos", 260, 395, "8536", 18), ("Cable Tie (Pack)", "Pkt", 38, 62, "3926", 18),
    ("Switch Socket Combo", "Nos", 95, 150, "8536", 18), ("Water Pump 1HP", "Nos", 4800, 6350, "8413", 18),
    ("Ceiling Fan 1200mm", "Nos", 1650, 2380, "8414", 18), ("Inverter 900VA", "Nos", 5200, 7100, "8504", 18),
    ("Battery 150Ah", "Nos", 9800, 12900, "8507", 28), ("Solar Lantern", "Nos", 640, 990, "9405", 12),
    ("PVC Conduit 20mm", "Mtr", 22, 36, "3917", 18), ("Distribution Board 8-way", "Nos", 1150, 1720, "8537", 18),
]
CUSTOMERS = [  # name, state, credit_days, monthly_invoices, ticket_mult, pay_delay_mean, pay_delay_std, flag
    ("Coromandel Infra Projects", "Tamil Nadu", 45, 3.0, 5.5, 8, 6, "big"),
    ("Sri Murugan Traders", "Tamil Nadu", 30, 2.2, 1.0, 4, 5, ""), ("Kaveri Enterprises", "Tamil Nadu", 30, 1.8, 1.1, 2, 4, ""),
    ("Adyar Hardware Mart", "Tamil Nadu", 30, 1.6, 0.9, 6, 5, ""), ("Velachery Electricals", "Tamil Nadu", 30, 1.5, 1.0, 0, 3, ""),
    ("T Nagar Lighting House", "Tamil Nadu", 45, 1.4, 1.3, 10, 7, ""), ("Madurai Power Systems", "Tamil Nadu", 45, 1.3, 1.4, 12, 8, ""),
    ("Salem Agro Tech", "Tamil Nadu", 30, 1.0, 0.8, 5, 4, ""), ("Trichy Builders Supply", "Tamil Nadu", 60, 1.2, 1.6, 15, 9, ""),
    ("Coimbatore Motors Pvt Ltd", "Tamil Nadu", 45, 1.2, 1.5, 7, 6, ""), ("Pondy Marine Services", "Puducherry", 30, 0.9, 1.0, 3, 4, ""),
    ("Bengaluru Smart Homes", "Karnataka", 30, 1.1, 1.4, 5, 5, ""), ("Kochi Solar Solutions", "Kerala", 30, 1.0, 1.2, 4, 4, ""),
    ("Hyderabad Retail Hub", "Telangana", 45, 0.9, 1.5, 9, 6, ""), ("Vizag Port Contractors", "Andhra Pradesh", 45, 0.8, 1.8, 11, 8, ""),
    ("Erode Textiles Ltd", "Tamil Nadu", 60, 0.8, 1.7, 14, 9, ""), ("Tirunelveli Agencies", "Tamil Nadu", 30, 0.7, 0.8, 6, 5, ""),
    ("Vellore Industrial Supplies", "Tamil Nadu", 30, 0.8, 1.0, 4, 4, ""), ("Hosur Auto Components", "Tamil Nadu", 45, 0.7, 1.3, 8, 6, ""),
    ("Nagercoil Electricals", "Tamil Nadu", 30, 0.6, 0.9, 3, 3, ""), ("Thanjavur Rice Mills", "Tamil Nadu", 30, 0.6, 1.1, 5, 4, ""),
    ("Zenith Fabrication Works", "Tamil Nadu", 30, 4.0, 1.0, 5, 4, "benford"),
    ("Anna Nagar Interiors", "Tamil Nadu", 30, 1.0, 0.9, 80, 12, "slow"), ("Guindy Engineering Co", "Tamil Nadu", 45, 0.9, 1.2, 70, 15, "slow"),
    ("OMR Infotech Parks", "Tamil Nadu", 45, 0.8, 1.6, 90, 18, "slow"),
    ("Karur Textile Mills", "Tamil Nadu", 30, 1.2, 1.0, 5, 4, "lapsed"), ("Dindigul Lock Works", "Tamil Nadu", 30, 1.0, 1.0, 4, 4, "lapsed"),
    ("Ooty Hill Resorts", "Tamil Nadu", 30, 0.5, 1.0, 6, 4, "new"),
]
SUPPLIERS = [("Havells Distribution - South", "Karnataka", 30), ("Polycab Wires Agency", "Tamil Nadu", 45),
             ("Luminous Power Tech Dealer", "Tamil Nadu", 30), ("Crompton Greaves Depot", "Maharashtra", 45),
             ("Anchor Switchgear Wholesale", "Tamil Nadu", 30), ("Exide Batteries Chennai", "Tamil Nadu", 30),
             ("Kirloskar Pumps Distributor", "Tamil Nadu", 60), ("Finolex Cables Agency", "Maharashtra", 45)]
EXPENSES = ["Salaries", "Rent", "Electricity Charges", "Freight Outward", "Telephone & Internet", "Sundry Expenses"]


class DemoCompany:
    """Generates internally consistent books. All sign conventions match the extractor (Dr = negative)."""

    def __init__(self, seed: int = 42):
        self.rnd = random.Random(seed)
        self.vouchers: list[dict] = []      # {guid,date,vtype,number,ref,narration,party,is_invoice,entries,inv,bills}
        self.ledgers: dict[str, dict] = {}
        self.open_bills: list[dict] = []
        self._seq: dict[str, int] = defaultdict(int)
        self._sold = defaultdict(lambda: defaultdict(float))
        self.injected: dict[str, list] = defaultdict(list)   # ground truth for the test-suite
        self.skipped_numbers: list[tuple[str, int]] = []
        self._build()

    # ------------------------------------------------------------------ helpers
    def _num(self, vtype: str, d: date, skip=False) -> str:
        fy = d.year if d.month >= 4 else d.year - 1
        key = f"{vtype}-{fy}"
        self._seq[key] += 2 if skip else 1
        if skip:
            self.skipped_numbers.append((vtype, self._seq[key] - 1))
        pre = {"Sales": "INV", "GST Sales": "GINV", "Purchase": "PUR", "Receipt": "RCT", "Payment": "PAY",
               "Journal": "JV", "Contra": "CNT"}.get(vtype, "VCH")
        return f"{pre}/{str(fy)[2:]}-{str(fy + 1)[2:]}/{self._seq[key]:04d}"

    def _add(self, d, vtype, party, entries, inv=None, bills=None, narration="", skip=False, invoice=False):
        v = {"guid": f"vch-{len(self.vouchers) + 1:06d}", "date": d, "vtype": vtype, "number": self._num(vtype, d, skip),
             "ref": "", "narration": narration, "party": party, "is_invoice": 1 if invoice else 0,
             "entries": entries, "inv": inv or [], "bills": bills or []}
        assert abs(sum(a for _, a in entries)) < 0.011, (v["number"], entries)
        self.vouchers.append(v)
        return v

    def _workday(self, y, m):
        r = self.rnd
        while True:
            d = date(y, m, r.randint(1, 28))
            if d.weekday() != 6 or r.random() < 0.03:
                return d

    # ------------------------------------------------------------------ build books
    def _build(self):
        r = self.rnd
        months = []
        d = BOOKS_FROM
        while d <= DATA_END:
            months.append((d.year, d.month))
            d = date(d.year + (d.month == 12), 1 if d.month == 12 else d.month + 1, 1)

        stock_qty = {i[0]: float(r.randint(15, 60)) for i in ITEMS}
        self.item_open = dict(stock_qty)
        self._stock = stock_qty
        pending: dict[tuple, list] = defaultdict(list)       # (customer, pay_date) -> [(bill, amount)]
        pay_sup: dict[tuple, list] = defaultdict(list)
        self.cust = {c[0]: c for c in CUSTOMERS}

        # opening bills (money already owed before the books start)
        for cname, amt, bd in [("Anna Nagar Interiors", 96500, date(2025, 2, 11)), ("OMR Infotech Parks", 188400, date(2025, 3, 3)),
                               ("Trichy Builders Supply", 72250, date(2025, 3, 20)), ("Madurai Power Systems", 54300, date(2025, 3, 27))]:
            self.open_bills.append({"ledger": cname, "amount": -amt, "date": bd, "name": f"OPN-{cname[:3].upper()}-{bd:%m%d}",
                                    "credit": self.cust[cname][2], "adv": 0})
        for sname, amt, bd in [("Polycab Wires Agency", 143000, date(2025, 3, 18)), ("Exide Batteries Chennai", 88800, date(2025, 3, 25))]:
            self.open_bills.append({"ledger": sname, "amount": amt, "date": bd, "name": f"OPN-{sname[:3].upper()}-{bd:%m%d}",
                                    "credit": 30, "adv": 0})
        # schedule settlement of opening bills
        for ob in self.open_bills:
            if ob["amount"] < 0:
                c = self.cust[ob["ledger"]]
                pdate = ob["date"] + timedelta(days=ob["credit"] + max(0, int(r.gauss(c[5], c[6]))))
                if pdate <= DATA_END and c[7] != "slow":
                    pending[(ob["ledger"], pdate)].append((ob["name"], -ob["amount"]))
            else:
                pdate = ob["date"] + timedelta(days=40)
                pay_sup[(ob["ledger"], pdate)].append((ob["name"], ob["amount"]))

        n_invoice_total = 0
        for (y, m) in months:
            season = 1.35 if m in (10, 11) else (0.85 if m in (6, 7) else 1.0)
            growth = 1 + 0.025 * months.index((y, m))
            # ---- sales (collected first so voucher numbers run in date order, like real books)
            todo = []
            for cust in CUSTOMERS:
                cname, state, credit, rate, ticket, dmean, dstd, flag = cust
                mdate = date(y, m, 1)
                if flag == "lapsed" and mdate > date(2026, 5, 31):
                    continue
                if flag == "new" and mdate < date(2026, 9, 1):
                    continue
                n = self._poisson(rate * season * growth * (1.4 if flag == "new" else 1))
                for _ in range(n):
                    d = self._workday(y, m)
                    if d <= DATA_END:
                        todo.append((d, cust))
            todo.sort(key=lambda t: (t[0], t[1][0]))
            for d, (cname, state, credit, rate, ticket, dmean, dstd, flag) in todo:
                lines = self._sale_lines(flag, ticket, d)
                taxable = round(sum(q * rt for _, q, rt, _g in lines), 2)
                tax_by_rate = defaultdict(float)
                for nm, q, rt, g in lines:
                    tax_by_rate[g] += q * rt * g / 100
                tax = round(sum(tax_by_rate.values()), 2)
                total = round(taxable + tax, 2)
                intra = state == "Tamil Nadu"
                vtype = "GST Sales" if r.random() < 0.3 else "Sales"
                ent = [(cname, -total), ("Sales - GST", taxable)]
                if intra:
                    ent += [("Output CGST", round(tax / 2, 2)), ("Output SGST", round(tax - round(tax / 2, 2), 2))]
                else:
                    ent += [("Output IGST", tax)]
                inv = [(nm, -q, rt, round(q * rt, 2)) for nm, q, rt, _g in lines]
                for nm, q, _rt, _g in lines:
                    stock_qty[nm] -= q
                    self._sold[(y, m)][nm] += q
                skip = r.random() < 0.012
                narr = r.choice(["", "", "Being goods sold", "Supply as per PO", "M/s A&B <trial> supply"])
                v = self._add(d, vtype, cname, ent, inv, [], narr, skip, True)
                v["bills"] = [(cname, v["number"], -total, "New Ref", credit)]
                self._schedule_payment(pending, cname, v["number"], total, d, credit, dmean, dstd, flag)
        # injected anomalies on sales: duplicates + outliers
        sales = [v for v in self.vouchers if v["vtype"] in ("Sales", "GST Sales") and v["party"] != "Zenith Fabrication Works"]
        for v in r.sample(sales[100:], 3):
            self._dup(v)
        for v in r.sample(sales[60:], 2):
            self._scale_voucher(v, 25)

        # ---- purchases: demand driven (what was sold that month is restocked), item j buys from supplier j % 8
        last_buy = {"Inverter 900VA": ((2025, 12), 25), "Solar Lantern": ((2026, 3), 45)}
        for (y, m) in months:
            ptodo = []
            for si, (sname, state, credit) in enumerate(SUPPLIERS):
                mine = [it for j, it in enumerate(ITEMS) if j % 8 == si]
                lines = []
                for nm, uom, buy, sell, hsn, g in mine:
                    lb = last_buy.get(nm)
                    if lb and (y, m) > lb[0]:
                        continue
                    q = int(round(self._sold[(y, m)][nm] * r.uniform(0.95, 1.08)))
                    if lb and (y, m) == lb[0]:
                        q += lb[1]
                    if q > 0:
                        lines.append((nm, q, round(buy * r.uniform(0.97, 1.03), 2), g))
                if lines:
                    ptodo.append((self._workday(y, m), sname, state, credit, lines))
            ptodo.sort(key=lambda t: (t[0], t[1]))
            for d, sname, state, credit, lines in ptodo:
                taxable = round(sum(q * rt for _, q, rt, _ in lines), 2)
                tax = round(sum(q * rt * g / 100 for _, q, rt, g in lines), 2)
                total = round(taxable + tax, 2)
                ent = [("Purchase - GST", -taxable)]
                ent += [("Input CGST", -round(tax / 2, 2)), ("Input SGST", -round(tax - round(tax / 2, 2), 2))] if state == "Tamil Nadu" else [("Input IGST", -tax)]
                ent += [(sname, total)]
                inv = [(nm, q, rt, -round(q * rt, 2)) for nm, q, rt, _ in lines]
                for nm, q, *_ in lines:
                    stock_qty[nm] += q
                v = self._add(d, "Purchase", sname, ent, inv, [], "Goods purchased", False, True)
                v["bills"] = [(sname, v["number"], total, "New Ref", credit)]
                pdate = d + timedelta(days=credit + r.randint(0, 8))
                if pdate <= DATA_END:
                    pay_sup[(sname, pdate)].append((v["number"], total))
        for (y, m) in months:
            # ---- running expenses
            exp_plan = [("Salaries", 180000 * (1 + 0.01 * months.index((y, m))), True), ("Rent", 45000, True),
                        ("Electricity Charges", r.uniform(8000, 13000), False), ("Telephone & Internet", r.uniform(3000, 4200), False),
                        ("Freight Outward", r.uniform(9000, 26000), False)]
            for led, amt, rnd in exp_plan:
                d = date(y, m, min(28, 5 if led != "Salaries" else 28))
                if d > DATA_END:
                    continue
                amt = round(amt / 100) * 100 if rnd else round(amt, 2)
                self._add(d, "Payment", "", [(led, -amt), ("HDFC Bank", amt)], narration=f"{led} for {d:%b %Y}")
            d = date(y, m, 15)
            if d <= DATA_END:
                self._add(d, "Contra", "", [("Cash", -25000), ("HDFC Bank", 25000)], narration="Cash withdrawal")
            if m in (6, 9, 12, 3) and date(y, m, 28) <= DATA_END:
                self._add(date(y, m, 28), "Receipt", "", [("HDFC Bank", -4200.0), ("Interest Received", 4200.0)], narration="Bank interest")

        # ---- settlements
        for (cname, pdate), items in sorted(pending.items(), key=lambda kv: kv[0][1]):
            if pdate > DATA_END:
                continue
            tot = round(sum(a for _, a in items), 2)
            v = self._add(pdate, "Receipt", cname, [("HDFC Bank", -tot), (cname, tot)], narration="Payment received")
            v["bills"] = [(cname, b, a, "Agst Ref", 0) for b, a in items]
        for (sname, pdate), items in sorted(pay_sup.items(), key=lambda kv: kv[0][1]):
            if pdate > DATA_END:
                continue
            tot = round(sum(a for _, a in items), 2)
            v = self._add(pdate, "Payment", sname, [(sname, -tot), ("HDFC Bank", tot)], narration="Supplier payment")
            v["bills"] = [(sname, b, -a, "Agst Ref", 0) for b, a in items]

        # ---- suspicious payments: round, undocumented, Sunday-dated
        for d, amt in [(date(2026, 2, 8), 250000), (date(2026, 6, 14), 500000), (date(2026, 10, 18), 300000)]:
            sv = self._add(d, "Payment", "", [("Sundry Expenses", -amt), ("HDFC Bank", amt)], narration="")
            self.injected["undocumented"].append(sv["number"])
        # a credit note
        cn_src = [v for v in self.vouchers if v["vtype"] == "Sales" and v["date"] > date(2026, 5, 1)][5]
        q = 2
        nm, uom, buy, sell, hsn, g = ITEMS[2]
        amt = round(q * sell, 2)
        tax = round(amt * g / 100, 2)
        v = self._add(cn_src["date"] + timedelta(days=9), "Credit Note", cn_src["party"],
                      [(cn_src["party"], round(amt + tax, 2)), ("Sales - GST", -amt), ("Output CGST", -round(tax / 2, 2)), ("Output SGST", -round(tax - round(tax / 2, 2), 2))],
                      [(nm, q, sell, -amt)], [], "Sales return", False, True)
        stock_qty[nm] += q
        v["bills"] = [(cn_src["party"], v["number"], round(amt + tax, 2), "New Ref", 0)]

        self.vouchers.sort(key=lambda v: (v["date"], v["guid"]))
        self.stock_close = stock_qty
        self._ledger_masters()

    def _poisson(self, lam):
        L, k, p = pow(2.718281828, -lam), 0, 1.0
        while True:
            p *= self.rnd.random()
            if p <= L:
                return k
            k += 1

    def _sale_lines(self, flag, ticket, d):
        r = self.rnd
        if flag == "benford":
            target = r.uniform(40000, 48500)
            nm, uom, buy, sell, hsn, g = ITEMS[3]          # low unit price => invoice total lands very close to target
            rate = round(sell * r.uniform(0.97, 1.03), 2)
            return [(nm, max(1, round(target / (rate * 1.18))), rate, 18)]
        out = []
        for nm, uom, buy, sell, hsn, g in r.sample(ITEMS, r.choice([1, 2, 2, 3])):
            if nm == "Solar Lantern" and d > date(2026, 3, 31):
                continue
            if nm == "Inverter 900VA" and d > date(2025, 12, 31):
                continue
            q = max(1, int((r.randint(2, 20) if sell < 3000 else r.randint(1, 6)) * ticket))
            out.append((nm, q, round(sell * r.uniform(0.95, 1.05), 2), g))
        if not out:
            nm, uom, buy, sell, hsn, g = ITEMS[2]
            out.append((nm, 5, sell, g))
        return out

    def _schedule_payment(self, pending, cname, bill, total, d, credit, dmean, dstd, flag):
        r = self.rnd
        if flag == "slow" and r.random() < 0.28:
            return  # never paid
        delay = int(round(r.gauss(dmean, dstd)))
        pdate = d + timedelta(days=max(3, credit + delay))
        if r.random() < 0.15 and total > 20000:  # part payments
            first = round(total * 0.5, 2)
            pending[(cname, pdate)].append((bill, first))
            pending[(cname, pdate + timedelta(days=22))].append((bill, round(total - first, 2)))
        else:
            pending[(cname, pdate)].append((bill, total))

    def _dup(self, v):
        d = v["date"]
        ent = [(l, a) for l, a in v["entries"]]
        nv = self._add(d, v["vtype"], v["party"], ent, list(v["inv"]), [], v["narration"], False, True)
        for n_, q_, _r, _a in v["inv"]:
            self._stock[n_] += q_                      # the duplicate moves stock too, exactly as Tally would
        nv["bills"] = [(v["party"], nv["number"], v["bills"][0][2], "New Ref", v["bills"][0][4])]
        self.injected["duplicates"].append(nv["number"])

    def _scale_voucher(self, v, k):
        """Price slip: every rate (and therefore every amount) is k times too high, quantities are right."""
        self.injected["outliers"].append(v["number"])
        v["entries"] = [(l, round(a * k, 2)) for l, a in v["entries"]]
        v["inv"] = [(n, q, round(r_ * k, 2), round(a * k, 2)) for n, q, r_, a in v["inv"]]
        v["bills"] = [(p, b, round(a * k, 2), t, c) for p, b, a, t, c in v["bills"]]
        # settlement receipts that reference this bill are intentionally left unchanged -> it stays open

    def _ledger_masters(self):
        bal = defaultdict(float)
        for v in self.vouchers:
            for l, a in v["entries"]:
                bal[l] += a
        opening = defaultdict(float)
        for ob in self.open_bills:
            opening[ob["ledger"]] += ob["amount"]
        opening.update({"HDFC Bank": -820000.0, "Cash": -45000.0, "Capital Account - Owner": 2500000.0})
        defs = []
        for c in CUSTOMERS:
            defs.append((c[0], "Sundry Debtors", c[1], c[2]))
        for s in SUPPLIERS:
            defs.append((s[0], "Sundry Creditors", s[1], s[2]))
        defs += [("HDFC Bank", "Bank Accounts", "Tamil Nadu", 0), ("Cash", "Cash-in-Hand", "Tamil Nadu", 0),
                 ("Sales - GST", "Sales Accounts", "", 0), ("Purchase - GST", "Purchase Accounts", "", 0),
                 ("Output CGST", "Duties & Taxes", "", 0), ("Output SGST", "Duties & Taxes", "", 0), ("Output IGST", "Duties & Taxes", "", 0),
                 ("Input CGST", "Duties & Taxes", "", 0), ("Input SGST", "Duties & Taxes", "", 0), ("Input IGST", "Duties & Taxes", "", 0),
                 ("Interest Received", "Indirect Incomes", "", 0), ("Capital Account - Owner", "Capital Account", "", 0)]
        defs += [(e, "Indirect Expenses" if e != "Freight Outward" else "Direct Expenses", "", 0) for e in EXPENSES]
        for name, parent, state, credit in defs:
            dp = {"Sundry Debtors": 1, "Bank Accounts": 1, "Cash-in-Hand": 1, "Purchase Accounts": 1, "Indirect Expenses": 1,
                  "Direct Expenses": 1}.get(parent, 0)
            self.ledgers[name] = {"guid": f"led-{len(self.ledgers) + 1:04d}", "name": name, "parent": parent, "dp": dp,
                                  "open": round(opening.get(name, 0.0), 2), "close": round(opening.get(name, 0.0) + bal.get(name, 0.0), 2),
                                  "state": state, "pan": "", "gstn": ("33AAAAA%04dA1Z5" % (len(self.ledgers) * 37 % 10000)) if state else "",
                                  "credit": credit}

    # ------------------------------------------------------------------ rows by table
    def table_rows(self, table: str, d0: date | None, d1: date | None) -> list[list]:
        def inr(d):
            return (d0 is None or d >= d0) and (d1 is None or d <= d1)
        vs = [v for v in self.vouchers if inr(v["date"])]
        if table == "mst_group":
            return [[f"grp-{i}", n, p, pg, rv, dp, agp] for i, (n, p, pg, rv, dp, agp) in enumerate(GROUPS, 1)]
        if table == "mst_ledger":
            return [[l["guid"], l["name"], l["parent"], l["dp"], l["open"], l["close"], l["state"], l["pan"], l["gstn"], l["credit"]]
                    for l in self.ledgers.values()]
        if table == "mst_vouchertype":
            return [[f"vt-{i}", n, p] for i, (n, p) in enumerate(VOUCHER_TYPES, 1)]
        if table == "mst_stock_item":
            out = []
            for i, (nm, uom, buy, sell, hsn, g) in enumerate(ITEMS, 1):
                oq, cq = self.item_open[nm], self.stock_close[nm]
                out.append([f"itm-{i}", nm, "", "", uom, oq, -round(oq * buy, 2), cq, buy, -round(cq * buy, 2), hsn, g])
            return out
        if table == "mst_opening_bill_allocation":
            return [[b["ledger"], b["amount"], b["date"], b["name"], b["credit"], b["adv"]] for b in self.open_bills]
        if table == "trn_voucher":
            return [[v["guid"], v["date"], v["vtype"], v["number"], v["ref"], v["narration"], v["party"], "", v["is_invoice"]] for v in vs]
        if table == "trn_accounting":
            return [[v["guid"], l, a] for v in vs for l, a in v["entries"]]
        if table == "trn_inventory":
            return [[v["guid"], n, q, r_, a, "Main Location"] for v in vs for n, q, r_, a in v["inv"]]
        if table == "trn_bill":
            return [[v["guid"], p, b, a, t, c] for v in vs for p, b, a, t, c in v["bills"]]
        raise KeyError(table)


# ---------------------------------------------------------------------------- HTTP mock
def _fmt(val, ftype):
    if ftype == "date":
        return "ñ" if val in ("", None) else val.strftime("%Y-%m-%d")
    if ftype == "logical":
        return str(int(val))
    if ftype in ("amount", "rate"):
        return f"{float(val):.2f}"
    if ftype in ("quantity", "number"):
        f = float(val)
        return str(int(f)) if f == int(f) else f"{f:.4f}"
    return "" if val is None else str(val)


class MockTallyServer:
    def __init__(self, company: DemoCompany | None = None, port: int = 0, name: str = COMPANY):
        self.data = company or DemoCompany()
        self.name = name
        self.defs = load_definitions()
        self.alter_master, self.alter_txn = 1000, 5000
        self.requests: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = raw.decode("utf-16-le")
                out = outer.handle(body).encode("utf-16-le")
                self.send_response(200)
                self.send_header("Content-Type", "text/xml;charset=utf-16")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # --------------------------------------------------------------
    def handle(self, xml: str) -> str:
        m = re.search(r'<COLLECTION NAME="MyCollection"><TYPE>(\w+)</TYPE>', xml)
        if not m:
            return "<ENVELOPE></ENVELOPE>"
        routes = re.findall(r"<REPEAT>MyLine\d\d : (\w+)</REPEAT>", xml)[1:]
        has_filter = "<FILTER>" in xml
        ctype = m.group(1)
        sv_company = re.search(r"<SVCURRENTCOMPANY>(.*?)</SVCURRENTCOMPANY>", xml)
        if sv_company and html.unescape(sv_company.group(1)) != self.name:
            return "<ENVELOPE></ENVELOPE>"
        f0 = re.search(r"<SVFROMDATE>(.*?)</SVFROMDATE>", xml)
        f1 = re.search(r"<SVTODATE>(.*?)</SVTODATE>", xml)
        d0, d1 = (self._pd(f0.group(1)) if f0 else None), (self._pd(f1.group(1)) if f1 else None)
        key = (ctype,) + tuple(routes)
        self.requests.append(".".join(key))
        if key == ("Company",):
            if has_filter:
                tbl = self.defs["company_info"]
                last = max((v["date"] for v in self.data.vouchers), default=BOOKS_FROM)
                rows = [[self.name, BOOKS_FROM, last, self.alter_master, self.alter_txn]]
            else:
                tbl, rows = self.defs["company_list"], [[self.name]]
        else:
            name = {("Group",): "mst_group", ("Ledger",): "mst_ledger", ("VoucherType",): "mst_vouchertype",
                    ("StockItem",): "mst_stock_item", ("Ledger", "BillAllocations"): "mst_opening_bill_allocation",
                    ("Voucher",): "trn_voucher", ("Voucher", "AllLedgerEntries"): "trn_accounting",
                    ("Voucher", "AllInventoryEntries"): "trn_inventory",
                    ("Voucher", "AllLedgerEntries", "BillAllocations"): "trn_bill"}[key]
            tbl = self.defs[name]
            rows = self.data.table_rows(name, d0 if name.startswith("trn_") else None, d1 if name.startswith("trn_") else None)
        types = [f["type"] for f in tbl["fields"]]
        parts = ["<ENVELOPE>"]
        for row in rows:
            parts.append("\r\n")
            for i, (val, t) in enumerate(zip(row, types), 1):
                parts.append(f"<F{i:02d}>{html.escape(_fmt(val, t), quote=False)}</F{i:02d}>")
            if len(key) > 1:
                parts.append("<FLDBLANK></FLDBLANK>")
        parts.append("\r\n</ENVELOPE>")
        return "".join(parts)

    @staticmethod
    def _pd(s: str) -> date:
        mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        d, m, y = s.split("-")
        return date(int(y), mon.index(m) + 1, int(d))
