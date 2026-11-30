from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__


def _utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv=None) -> int:
    _utf8_console()
    ap = argparse.ArgumentParser(prog="tallypulse", description="Tally Prime -> Power BI pipeline with built-in insights")
    ap.add_argument("--version", action="version", version=f"TallyPulse {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="extract from Tally and build the Power BI model (default)")
    r.add_argument("--config", default="config.yaml")
    r.add_argument("--force", action="store_true", help="ignore the cache and re-extract everything")
    r.add_argument("--recent", type=int, metavar="N", help="fast refresh: re-extract only the last N months of vouchers")
    r.add_argument("--as-of", help="report date YYYY-MM-DD (default: today)")
    r.add_argument("--no-excel", action="store_true", help="skip the Excel workbook")

    c = sub.add_parser("companies", help="list companies open in Tally (connection test)")
    c.add_argument("--config", default="config.yaml")

    d = sub.add_parser("demo", help="build the model from a built-in fake Tally company (no Tally needed)")
    d.add_argument("--out", default="sample_output")
    d.add_argument("--no-excel", action="store_true")

    m = sub.add_parser("mock", help="serve the demo company on a fake Tally XML port (to test config.yaml)")
    m.add_argument("--port", type=int, default=9000)

    sub.add_parser("powerbi", help="(re)generate Power Query, DAX, theme and setup guide only")

    a = ap.parse_args(argv)
    cmd = a.cmd or "run"
    if a.cmd is None:
        a = ap.parse_args(["run"])

    from .config import load_config
    from .tally_client import TallyError

    try:
        if cmd == "run":
            from .pipeline import run
            cfg = load_config(a.config)
            run(cfg, force=a.force, recent=a.recent, as_of=a.as_of, excel=not a.no_excel)
        elif cmd == "companies":
            from .tally_client import TallyClient, load_definitions
            cfg = load_config(a.config)
            t = cfg["tally"]
            names = TallyClient(t["host"], t["port"], "", 30, 1).list_companies(load_definitions())
            print("Companies open in Tally:" if names else "Connected, but no company is open in Tally.")
            for n in names:
                print("  -", n)
        elif cmd == "demo":
            from .config import DEFAULTS
            import copy
            from .mock_tally import COMPANY, MockTallyServer
            from .pipeline import run
            out = Path(a.out)
            cfg = copy.deepcopy(DEFAULTS)
            srv = MockTallyServer().start()
            try:
                cfg["tally"].update(host="127.0.0.1", port=srv.port, company=COMPANY)
                cfg["model"]["as_of"] = "2026-11-29"
                cfg["output"].update(folder=str(out), cache_folder=str(out / "_cache"))
                print(f"Demo: fake Tally company '{COMPANY}' on port {srv.port}")
                run(cfg, excel=not a.no_excel)
            finally:
                srv.stop()
        elif cmd == "mock":
            from .mock_tally import COMPANY, MockTallyServer
            srv = MockTallyServer(port=a.port).start()
            print(f"Fake Tally running on localhost:{srv.port} with company '{COMPANY}'. Press Ctrl+C to stop.")
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                srv.stop()
        elif cmd == "powerbi":
            from .powerbi_gen import write_assets
            for p in write_assets("powerbi"):
                print("wrote", p)
    except TallyError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 2
    return 0
