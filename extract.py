"""Pulls raw tables out of Tally (or the mock) with per-month caching and AlterID based change detection."""
from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path
from typing import Callable

import pandas as pd

from . import __version__
from .tally_client import TallyClient, TallyError, cast_frame, load_definitions, month_chunks

MASTERS = ["mst_group", "mst_ledger", "mst_vouchertype", "mst_stock_item", "mst_opening_bill_allocation"]
TXNS = ["trn_voucher", "trn_accounting", "trn_inventory", "trn_bill"]


def _read_cache(path: Path, tbl: dict) -> pd.DataFrame:
    cols = [f["name"] for f in tbl["fields"]]
    df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8")
    return df[cols] if len(df) else pd.DataFrame({c: [] for c in cols}, dtype=object)


def _write_cache(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False, encoding="utf-8")


def _to_date(val, fallback: date) -> date:
    if val in (None, "", "auto"):
        return fallback
    if isinstance(val, pd.Timestamp):
        return val.date()
    if isinstance(val, date):
        return val
    return pd.Timestamp(str(val)).date()


def extract(cfg: dict, log: Callable[[str], None] = print, force: bool = False, recent_months: int | None = None):
    """Returns (raw_tables, company_info, stats)."""
    t = cfg["tally"]
    cache = Path(cfg["output"]["cache_folder"])
    defs = load_definitions()
    client = TallyClient(t["host"], t["port"], t["company"], t["timeout_seconds"], t["retries"], log)

    info = client.company_info(defs)
    if info is None:
        try:
            names = TallyClient(t["host"], t["port"], "", t["timeout_seconds"], 1, log).list_companies(defs)
        except TallyError:
            names = []
        hint = f" Companies currently open in Tally: {', '.join(names)}." if names else " No company seems to be open in Tally."
        wanted = f"'{t['company']}'" if t["company"] else "the active company"
        raise TallyError(f"Could not read {wanted} from Tally.{hint} Open the company in Tally and check the name in config.yaml.")
    log(f"Connected to Tally - company: {info['name']}  (AlterID master {info['alter_id_master']}, voucher {info['alter_id_transaction']})")

    books_from = info["books_from"].date() if pd.notna(info["books_from"]) else date.today().replace(month=4, day=1)
    last_vch = info["last_voucher_date"].date() if pd.notna(info["last_voucher_date"]) else date.today()
    d_from = _to_date(t["from_date"], books_from)
    d_to = _to_date(t["to_date"], last_vch)
    if d_from > d_to:
        raise TallyError(f"from_date {d_from} is after to_date {d_to}")

    state_path = cache / "state.json"
    fingerprint = {"company": info["name"], "from": str(d_from), "to": str(d_to), "version": __version__,
                   "alter_id_master": info["alter_id_master"], "alter_id_transaction": info["alter_id_transaction"]}
    old = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    if force and cache.exists():
        shutil.rmtree(cache)
        old = {}
    unchanged = old == fingerprint and all((cache / "masters" / f"{m}.csv").exists() for m in MASTERS)
    chunks = month_chunks(d_from, d_to)
    stats = {"requests": 0, "chunks_total": len(chunks), "chunks_fetched": 0, "mode": ""}

    raw: dict[str, pd.DataFrame] = {}
    if unchanged and all((cache / tb / f"{c0:%Y-%m}.csv").exists() for tb in TXNS for c0, _ in chunks):
        stats["mode"] = "cache (Tally data unchanged since last run - no extraction needed)"
        log("Tally data unchanged since last run (AlterID match) - using cache")
    else:
        stats["mode"] = "full" if not recent_months else f"fast (last {recent_months} month(s) only)"
        recent_cut = None
        if recent_months and old.get("company") == info["name"] and old.get("from") == str(d_from):
            recent_cut = chunks[max(0, len(chunks) - recent_months)][0]
        log(f"Extracting masters ({len(MASTERS)} tables) for {d_from} -> {d_to}")
        for m in MASTERS:
            _write_cache(client.fetch(defs[m], d_from, d_to), cache / "masters" / f"{m}.csv")
            stats["requests"] += 1
        for i, (c0, c1) in enumerate(chunks, 1):
            have = all((cache / tb / f"{c0:%Y-%m}.csv").exists() for tb in TXNS)
            if recent_cut is not None and c0 < recent_cut and have:
                continue
            log(f"  [{i}/{len(chunks)}] vouchers {c0:%b %Y}")
            for tb in TXNS:
                _write_cache(client.fetch(defs[tb], c0, c1), cache / tb / f"{c0:%Y-%m}.csv")
                stats["requests"] += 1
            stats["chunks_fetched"] += 1
        cache.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(fingerprint), encoding="utf-8")

    for m in MASTERS:
        raw[m] = cast_frame(_read_cache(cache / "masters" / f"{m}.csv", defs[m]), defs[m])
    for tb in TXNS:
        frames = [_read_cache(cache / tb / f"{c0:%Y-%m}.csv", defs[tb]) for c0, _ in chunks]
        frames = [f for f in frames if len(f)]
        df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame({f["name"]: [] for f in defs[tb]["fields"]}, dtype=object)
        raw[tb] = cast_frame(df, defs[tb])
    # a voucher belongs to exactly one month; drop accidental duplicates defensively
    raw["trn_voucher"] = raw["trn_voucher"].drop_duplicates("guid").reset_index(drop=True)

    company = {"name": info["name"], "books_from": pd.Timestamp(books_from), "alter_id_master": info["alter_id_master"],
               "alter_id_transaction": info["alter_id_transaction"], "from": d_from, "to": d_to}
    return raw, company, stats
