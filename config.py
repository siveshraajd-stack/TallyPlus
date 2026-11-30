from __future__ import annotations

import copy
from pathlib import Path

import yaml

DEFAULTS = {
    "tally": {
        "host": "localhost", "port": 9000, "company": "", "from_date": "auto",
        "to_date": "auto", "chunk": "month", "timeout_seconds": 600, "retries": 3,
    },
    "model": {
        "as_of": "auto", "default_credit_days": 30,
        "anomaly_flag_threshold": 25, "forecast_weeks": 13,
    },
    "output": {"folder": "output", "cache_folder": "output/_cache"},
}


def _merge(base: dict, over: dict) -> dict:
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path: str | Path | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    p = Path(path) if path else Path("config.yaml")
    if p.exists():
        with open(p, encoding="utf-8") as fh:
            _merge(cfg, yaml.safe_load(fh) or {})
    elif path:
        raise FileNotFoundError(f"Config file not found: {p}")
    return cfg
