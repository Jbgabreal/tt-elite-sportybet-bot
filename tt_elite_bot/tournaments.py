"""SportyBet table-tennis tournament ids, names, and listing URLs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

# Sportradar / SportyBet ids used on sportybet.com/ng table tennis.
TOURNAMENT_TT_ELITE = "36377"
TOURNAMENT_TT_CUP = "32129"

TOURNAMENT_NAMES: dict[str, str] = {
    TOURNAMENT_TT_ELITE: "TT Elite Series",
    TOURNAMENT_TT_CUP: "International TT Cup",
}

DEFAULT_TOURNAMENT_IDS: tuple[str, ...] = (
    TOURNAMENT_TT_ELITE,
    TOURNAMENT_TT_CUP,
)

SPORTYBET_TT_BASE = (
    "https://www.sportybet.com/ng/sport/tableTennis/sr:category:88/"
)

MIXED_TOURNAMENT_ID = "mixed"
MIXED_TOURNAMENT_NAME = "Mixed"


@dataclass(frozen=True)
class TournamentRef:
    tournament_id: str
    tournament_name: str
    url: str


def normalize_tournament_id(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    # Accept "sr:tournament:36377" or bare "36377".
    if "tournament:" in text.lower():
        text = text.split(":")[-1]
    # Combined SportyBet paths use underscore separators.
    text = text.split("_")[0].strip()
    return text


def tournament_name_for(tournament_id: object) -> str:
    tid = normalize_tournament_id(tournament_id)
    if tid == MIXED_TOURNAMENT_ID:
        return MIXED_TOURNAMENT_NAME
    return TOURNAMENT_NAMES.get(tid, f"Tournament {tid}" if tid else "Unknown")


def parse_tournament_ids(raw: object) -> list[str]:
    """
    Parse a comma-/space-separated list of tournament ids.

    Empty / missing → default both TT Elite + International TT Cup.
    """
    if raw is None:
        return list(DEFAULT_TOURNAMENT_IDS)
    if isinstance(raw, (list, tuple, set)):
        parts = [normalize_tournament_id(x) for x in raw]
    else:
        text = str(raw).strip()
        if not text:
            return list(DEFAULT_TOURNAMENT_IDS)
        # Also accept SportyBet combined path fragment.
        text = text.replace("sr:tournament:", "").replace("/", " ")
        parts = [
            normalize_tournament_id(p)
            for p in text.replace(";", ",").replace("|", ",").split(",")
        ]
        if len(parts) == 1 and "_" in str(raw):
            parts = [
                normalize_tournament_id(p)
                for p in str(raw).replace("sr:tournament:", "").split("_")
            ]
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if not p or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out or list(DEFAULT_TOURNAMENT_IDS)


def tournament_listing_url(tournament_id: str) -> str:
    tid = normalize_tournament_id(tournament_id)
    return f"{SPORTYBET_TT_BASE}sr:tournament:{tid}/"


def combined_listing_url(tournament_ids: Sequence[str]) -> str:
    ids = [normalize_tournament_id(t) for t in tournament_ids if normalize_tournament_id(t)]
    if not ids:
        ids = list(DEFAULT_TOURNAMENT_IDS)
    if len(ids) == 1:
        return tournament_listing_url(ids[0])
    joined = "_".join(f"sr:tournament:{tid}" for tid in ids)
    return f"{SPORTYBET_TT_BASE}{joined}/"


def tournament_refs(tournament_ids: Sequence[str]) -> list[TournamentRef]:
    refs: list[TournamentRef] = []
    for tid in parse_tournament_ids(list(tournament_ids)):
        refs.append(
            TournamentRef(
                tournament_id=tid,
                tournament_name=tournament_name_for(tid),
                url=tournament_listing_url(tid),
            )
        )
    return refs


def tag_from_tournament_ids(ids: Sequence[Optional[str]]) -> tuple[str, str]:
    """
    Collapse leg tournament ids into a ticket tag.

    One distinct id → that tournament; multiple → mixed.
    """
    cleaned = sorted(
        {
            normalize_tournament_id(x)
            for x in ids
            if normalize_tournament_id(x)
        }
    )
    if not cleaned:
        return TOURNAMENT_TT_ELITE, tournament_name_for(TOURNAMENT_TT_ELITE)
    if len(cleaned) == 1:
        tid = cleaned[0]
        return tid, tournament_name_for(tid)
    return MIXED_TOURNAMENT_ID, MIXED_TOURNAMENT_NAME
