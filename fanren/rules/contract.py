"""Locked core parameters ("规则契约", idea from AJstock, re-implemented).

A strategy that is live (or in shadow) has its core thresholds fingerprinted in
config/contracts.toml. Starting it with different core parameters under the same name is refused:
changing a threshold means a NEW strategy name, which goes through the eight gates again and
counts against the trial budget. This stops silent re-tuning (overfitting by small edits).

Only the operator edits contracts.toml; the AI and the evolution loop never write to it.
"""
from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONTRACTS = Path(__file__).resolve().parents[2] / "config" / "contracts.toml"


class ContractViolation(Exception):
    pass


def fingerprint(core: dict) -> str:
    canon = json.dumps({k: str(v) for k, v in sorted(core.items())}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Contract:
    name: str
    fingerprint: str
    note: str = ""


def load(path: Path = CONTRACTS) -> dict[str, Contract]:
    if not path.exists():
        return {}
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    return {n: Contract(n, v["fingerprint"], v.get("note", "")) for n, v in raw.get("strategy", {}).items()}


def check(name: str, core: dict, contracts: dict[str, Contract] | None = None) -> None:
    """Raise unless ``core`` matches the locked contract for ``name`` (unlocked names pass)."""
    contracts = load() if contracts is None else contracts
    c = contracts.get(name)
    if c is None:
        return
    got = fingerprint(core)
    if got != c.fingerprint:
        raise ContractViolation(
            f"strategy {name!r}: core parameters changed (locked {c.fingerprint}, got {got}). "
            "Use a new strategy name; it must pass the gates again and counts against the trial budget.")


def toml_entry(name: str, core: dict, note: str = "") -> str:
    """Text the operator pastes into config/contracts.toml to lock a strategy."""
    return f'[strategy."{name}"]\nfingerprint = "{fingerprint(core)}"\nnote = "{note}"\n'
