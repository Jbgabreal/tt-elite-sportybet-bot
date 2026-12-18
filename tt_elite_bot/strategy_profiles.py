"""Shared strategy profile registry and normalization."""
from __future__ import annotations

VALID_STRATEGY_PROFILES = ("alpha", "beta", "gamma")

def normalize_strategy_profile(value: object) -> str:
    cleaned = str(value or "alpha").strip().lower()
    return cleaned if cleaned in VALID_STRATEGY_PROFILES else "alpha"
