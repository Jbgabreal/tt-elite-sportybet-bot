"""Shared strategy profile registry and normalization."""
from __future__ import annotations

VALID_STRATEGY_PROFILES = ("alpha", "beta", "gamma", "delta")

# Profiles that enforce opponent same-day form vetoes (gamma-strict for delta).
OPPONENT_FORM_PROFILES = frozenset({"beta", "gamma", "delta"})
# Profiles that require opponent same-day net <= -1 (reject net >= 0).
NEGATIVE_OPPONENT_FORM_PROFILES = frozenset({"gamma", "delta"})

def normalize_strategy_profile(value: object) -> str:
    cleaned = str(value or "alpha").strip().lower()
    return cleaned if cleaned in VALID_STRATEGY_PROFILES else "alpha"


def strategy_profile_display_name(value: object) -> str:
    profile = normalize_strategy_profile(value)
    return {
        "alpha": "Alpha",
        "beta": "Beta",
        "gamma": "Gamma",
        "delta": "Delta",
    }.get(profile, profile.title())
