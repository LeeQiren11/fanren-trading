"""config/selection.toml (operator-owned; the AI cannot change it)."""
from __future__ import annotations

import tomllib
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[2] / "config" / "selection.toml"
MARKETS = ("cn_a", "hk", "us")


def load(path: Path = CONFIG) -> dict:
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    for m in MARKETS:
        if m not in cfg.get("markets", {}):
            raise ValueError(f"selection.toml 缺少市场 {m}")
    return cfg


def market(cfg: dict, mid: str) -> dict:
    return cfg["markets"][mid]


RESEARCH = Path(__file__).resolve().parents[2] / "config" / "research.toml"


def research_only_providers(path: Path = RESEARCH) -> set[str]:
    """Providers marked research_only in config/research.toml (akshare, yfinance, edgartools...).
    EDGAR company facts come through ``edgar`` as well as ``edgartools``; both count."""
    try:
        with open(path, "rb") as f:
            src = tomllib.load(f).get("sources", {})
    except FileNotFoundError:
        return set()
    out = {name.lower() for name, s in src.items() if s.get("research_only", True)}
    if "edgartools" in out:
        out.add("edgar")
    return out
