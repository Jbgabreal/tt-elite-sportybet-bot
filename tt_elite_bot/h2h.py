"""H2H verification: pongdata (HTTP) + ogtabletennis board + aiscore/scores24.

Preferred path is plain-HTTP ``pongdata.com`` (``/today`` + ``/tomorrow``
boards, player-directory slug fallback, H2H pages, and player match lists for
same-day 0–3 sweeps). ``ogtabletennis.com/matches`` remains a
Playwright-rendered backup/cross-check. Cloudflare still blocks many ogtt /
aiscore / scores24 slug URLs. Fail-closed: unverifiable / <2 meetings →
``auto_pass=True`` (strategy rejects clean legs).
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional, Sequence
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# Optional Playwright / browser-context fetcher: (url) -> html | None
BrowserFetchFn = Callable[[str], Optional[str]]
# Rendered page fetcher (page.goto + inner_text/content): (url) -> text | None
RenderedFetchFn = Callable[[str], Optional[str]]

# Polish letters that NFKD does not fold to ASCII (notably ł/Ł).
_POLISH_FOLD = str.maketrans(
    {
        "ł": "l",
        "Ł": "l",
        "ą": "a",
        "Ą": "a",
        "ć": "c",
        "Ć": "c",
        "ę": "e",
        "Ę": "e",
        "ń": "n",
        "Ń": "n",
        "ó": "o",
        "Ó": "o",
        "ś": "s",
        "Ś": "s",
        "ź": "z",
        "Ź": "z",
        "ż": "z",
        "Ż": "z",
    }
)


@dataclass
class H2HMatch:
    winner: str
    loser: str
    score: str
    date: Optional[str] = None


@dataclass
class H2HReport:
    player_a: str
    player_b: str
    source: str
    matches: list[H2HMatch] = field(default_factory=list)
    verified: bool = False
    auto_pass: bool = False
    reason: str = ""
    url: str = ""
    # All-time H2H aggregates (series totals). Always populated when verified.
    meetings: int = 0
    wins_a: int = 0
    wins_b: int = 0
    # Recent H2H window (up to last ``recent_window`` individual meetings).
    recent_meetings: int = 0
    recent_wins_a: int = 0
    recent_wins_b: int = 0
    recent_window: int = 10
    # True when ``matches`` / strategy scoring use the recent window rather
    # than synthetic all-time totals (requires per-match history).
    uses_recent: bool = False
    # Days since the newest dated H2H meeting (None when dates unavailable).
    last_h2h_days_ago: Optional[int] = None
    # Wider recent history (up to ``h2h_lookback``, newest-first) used for
    # same-day H2H loss + extended-window floors. Empty when aggregate-only.
    lookback_matches: list[H2HMatch] = field(default_factory=list)

    @property
    def match_count(self) -> int:
        """Primary sample size for strategy (recent window when available)."""
        if self.uses_recent and self.recent_meetings > 0:
            return self.recent_meetings
        if self.meetings > 0:
            return self.meetings
        return len(self.matches)

    @property
    def recent_win_rate_a(self) -> Optional[float]:
        if self.recent_meetings <= 0:
            return None
        return self.recent_wins_a / self.recent_meetings

    @property
    def recent_win_rate_b(self) -> Optional[float]:
        if self.recent_meetings <= 0:
            return None
        return self.recent_wins_b / self.recent_meetings

    @property
    def all_time_win_rate_a(self) -> Optional[float]:
        if self.meetings <= 0:
            return None
        return self.wins_a / self.meetings

    @property
    def all_time_win_rate_b(self) -> Optional[float]:
        if self.meetings <= 0:
            return None
        return self.wins_b / self.meetings


@dataclass(frozen=True)
class OgttBoardCard:
    """One fixture card scraped from ogtabletennis.com/matches."""

    url: str
    surname_a: str
    given_a: str
    wins_a: int
    meetings: int
    surname_b: str
    given_b: str
    wins_b: int
    raw_text: str = ""

    @property
    def name_a(self) -> str:
        return f"{self.given_a} {self.surname_a}".strip()

    @property
    def name_b(self) -> str:
        return f"{self.given_b} {self.surname_b}".strip()


def normalize_player_name(name: str) -> str:
    """
    Normalize SportyBet-style names to 'Given Family'.

    SportyBet often renders ``Kowalski, Kamil`` (surname, given). Convert that
    to ``Kamil Kowalski`` before slug building.
    """
    text = (name or "").strip()
    if "," in text:
        left, right = [p.strip() for p in text.split(",", 1)]
        if left and right:
            return f"{right} {left}"
    return text


def fold_ascii(text: str) -> str:
    """Lowercase ASCII fold including Polish diacritics (ł→l, ś→s, …)."""
    translated = (text or "").translate(_POLISH_FOLD)
    normalized = unicodedata.normalize("NFKD", translated)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    return ascii_only.lower().strip()


def name_tokens(name: str) -> list[str]:
    """Token list for a player name after comma-normalize + ASCII fold."""
    folded = fold_ascii(normalize_player_name(name))
    return [t for t in re.split(r"[\s\-_/]+", folded) if t]


def surname_token(name: str) -> str:
    """Best-effort surname token (SportyBet ``Last, First`` → Last)."""
    raw = (name or "").strip()
    if "," in raw:
        left = raw.split(",", 1)[0].strip()
        if left:
            return fold_ascii(left).split()[0]
    tokens = name_tokens(raw)
    return tokens[-1] if tokens else ""


def names_match(left: str, right: str) -> bool:
    """True when two display names refer to the same player (order-insensitive)."""
    a = set(name_tokens(left))
    b = set(name_tokens(right))
    if not a or not b:
        return False
    if a == b:
        return True
    # Surname + given both present either way
    sa, sb = surname_token(left), surname_token(right)
    if sa and sb and sa == sb:
        given_a = a - {sa}
        given_b = b - {sb}
        if given_a and given_b and given_a == given_b:
            return True
        # Single shared given initial / token overlap
        if given_a & given_b:
            return True
    return False


def selection_in_name(selection: str, candidate: str) -> bool:
    """Whether ``selection`` identifies the winner/loser name."""
    if not selection or not candidate:
        return False
    if names_match(selection, candidate):
        return True
    sel = fold_ascii(selection)
    cand = fold_ascii(candidate)
    if sel and sel in cand:
        return True
    # Surname-only fallback when selection is long-form
    sur = surname_token(selection)
    return bool(sur) and sur in name_tokens(candidate)


def slugify_name(name: str) -> str:
    """Lowercase ASCII slug: 'Fan Zhendong' -> 'fan-zhendong'."""
    name = normalize_player_name(name)
    ascii_only = fold_ascii(name)
    ascii_only = re.sub(r"[^a-z0-9\s\-]", "", ascii_only)
    ascii_only = re.sub(r"[\s_]+", "-", ascii_only)
    ascii_only = re.sub(r"-+", "-", ascii_only).strip("-")
    return ascii_only


def surname_first_slug(full_name: str) -> str:
    """
    Convert names to surname-first slug (ogtabletennis style).

    ``Kowalski, Kamil`` / ``Kamil Kowalski`` → ``kowalski-kamil``.
    """
    raw = (full_name or "").strip()
    if "," in raw:
        left, right = [p.strip() for p in raw.split(",", 1)]
        if left and right:
            return slugify_name(f"{left} {right}")
    full_name = normalize_player_name(full_name)
    parts = [p for p in re.split(r"\s+", full_name.strip()) if p]
    if len(parts) >= 2:
        reordered = " ".join([parts[-1], *parts[:-1]])
        return slugify_name(reordered)
    return slugify_name(full_name)


def fixture_cache_key(player_a: str, player_b: str) -> str:
    """Canonical cache key independent of side / name order."""
    a = "|".join(sorted(name_tokens(player_a)))
    b = "|".join(sorted(name_tokens(player_b)))
    left, right = sorted([a, b])
    return f"{left}__{right}"


_SET_SCORE_RE = re.compile(r"(\d)\s*[-:–—]\s*(\d)")


def parse_set_score(score: str) -> Optional[tuple[int, int]]:
    """Parse a set scoreline like ``3-1`` / ``2 – 3`` into ``(left, right)``."""
    if not score:
        return None
    cleaned = str(score).replace("–", "-").replace("—", "-")
    cleaned = re.sub(r"\s+", "", cleaned)
    m = _SET_SCORE_RE.search(cleaned)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def is_decider_set_score(score: str) -> bool:
    """True when the match went to a 3–2 (BO5) deciding set, either orientation."""
    parsed = parse_set_score(score)
    if parsed is None:
        return False
    return set(parsed) == {3, 2}


def parse_h2h_match_date(raw: Optional[str]) -> Optional[date]:
    """Parse pongdata-style meeting dates (``Nov 21, 2026``) and ISO dates."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def compute_last_h2h_days_ago(
    matches: Sequence[H2HMatch],
    *,
    today: Optional[date] = None,
) -> Optional[int]:
    """Days since the newest dated meeting in ``matches`` (None if undated)."""
    as_of = today or date.today()
    dates = [
        parsed
        for m in matches
        if (parsed := parse_h2h_match_date(m.date)) is not None
    ]
    if not dates:
        return None
    newest = max(dates)
    return max(0, (as_of - newest).days)


def sort_matches_newest_first(matches: Sequence[H2HMatch]) -> list[H2HMatch]:
    """
    Stable newest-first ordering by parsed meeting date.

    Undated rows keep their relative order after all dated rows (treated as
    older than any dated meeting). PongData pages are already newest-first;
    this guard protects against reversed / mixed table order.
    """
    indexed = list(enumerate(matches))
    if not indexed:
        return []

    def _key(item: tuple[int, H2HMatch]) -> tuple[int, int, int]:
        idx, match = item
        parsed = parse_h2h_match_date(match.date)
        if parsed is None:
            # Push undated after dated; preserve input order among undated.
            return (1, 0, idx)
        # Negate ordinal so newer dates sort first.
        return (0, -parsed.toordinal(), idx)

    indexed.sort(key=_key)
    return [m for _, m in indexed]


def same_day_h2h_loss(
    matches: Sequence[H2HMatch],
    selection: str,
    *,
    today: Optional[date] = None,
) -> Optional[H2HMatch]:
    """
    Return the newest same-day H2H meeting where ``selection`` lost, if any.

    Bukola hard veto: never clean-qualify a player who already lost to this
    exact opponent earlier today (e.g. Kotwica lost to Przewlocki on Dec 13
    before the evening rematch).
    """
    as_of = today or date.today()
    losses = [
        m
        for m in matches
        if parse_h2h_match_date(m.date) == as_of
        and (
            selection_in_name(selection, m.loser)
            or names_match(selection, m.loser)
        )
    ]
    if not losses:
        return None
    # Prefer the first row when already newest-first; fall back to max date.
    return losses[0]


def sets_for_selection(
    match: H2HMatch, selection: str
) -> Optional[tuple[int, int]]:
    """
    Return ``(sets_won, sets_lost)`` for ``selection`` when a usable score exists.

    Winner is assumed to hold ``max(left, right)`` sets (BO5/BO7), so page
    orientation ``2-3`` still resolves correctly from winner/loser labels.
    """
    parsed = parse_set_score(match.score)
    if parsed is None:
        return None
    left, right = parsed
    won_sets, lost_sets = max(left, right), min(left, right)
    if selection_in_name(selection, match.winner) or names_match(
        selection, match.winner
    ):
        return won_sets, lost_sets
    if selection_in_name(selection, match.loser) or names_match(
        selection, match.loser
    ):
        return lost_sets, won_sets
    return None


def recent_set_dominance(
    matches: Sequence[H2HMatch],
    selection: str,
) -> tuple[Optional[float], int, int, Optional[float], int, int]:
    """
    Summarize recent set margins for ``selection``.

    Returns:
        set_win_rate, sets_won, sets_lost,
        decider_win_share, decider_wins, scored_wins
    """
    sets_won = sets_lost = 0
    scored_meetings = 0
    scored_wins = 0
    decider_wins = 0
    for m in matches:
        pair = sets_for_selection(m, selection)
        if pair is None:
            continue
        sw, sl = pair
        sets_won += sw
        sets_lost += sl
        scored_meetings += 1
        if selection_in_name(selection, m.winner) or names_match(
            selection, m.winner
        ):
            scored_wins += 1
            if is_decider_set_score(m.score):
                decider_wins += 1
    set_wr = (
        sets_won / (sets_won + sets_lost)
        if (sets_won + sets_lost) > 0
        else None
    )
    decider_share = (decider_wins / scored_wins) if scored_wins > 0 else None
    return set_wr, sets_won, sets_lost, decider_share, decider_wins, scored_wins


def build_ogtt_url(base: str, player_a: str, player_b: str) -> str:
    a = surname_first_slug(player_a)
    b = surname_first_slug(player_b)
    return f"{base.rstrip('/')}/{a}-vs-{b}"


def build_aiscore_url(base: str, player_a: str, player_b: str) -> str:
    a = slugify_name(player_a)
    b = slugify_name(player_b)
    return f"{base.rstrip('/')}/{a}-vs-{b}"


def build_scores24_url(base: str, player_a: str, player_b: str) -> str:
    """scores24.live style H2H slug — try given-family and surname-first."""
    a = slugify_name(player_a)
    b = slugify_name(player_b)
    return f"{base.rstrip('/')}/{a}-vs-{b}"


def build_scores24_surname_url(base: str, player_a: str, player_b: str) -> str:
    a = surname_first_slug(player_a)
    b = surname_first_slug(player_b)
    return f"{base.rstrip('/')}/{a}-vs-{b}"


def report_from_win_counts(
    player_a: str,
    player_b: str,
    *,
    wins_a: int,
    wins_b: int,
    source: str,
    url: str = "",
    lookback: int = 15,
    recent_window: int = 10,
) -> H2HReport:
    """
    Build a verified H2HReport from aggregate win counts.

    Synthetic meeting rows use the caller's SportyBet display names so
    selection matching stays stable for ``Last, First`` strings.

    Aggregate-only sources (ogtt board, series totals without a meeting list)
    have no chronological history, so recent == all-time fallback.
    """
    wins_a = max(0, int(wins_a))
    wins_b = max(0, int(wins_b))
    meetings = wins_a + wins_b
    # Keep the full aggregate record (not a truncated lookback sample) so
    # win-rate math matches the board (e.g. 37-21 over 58, not a 15-meeting slice).
    _ = lookback  # reserved for chronological HTML parsers
    hard_cap = 200
    synth_wins_a, synth_wins_b = wins_a, wins_b
    if meetings > hard_cap and meetings > 0:
        # Rare: proportionally downsample huge histories without flipping the leader.
        ratio_a = wins_a / meetings
        keep_a = max(1 if wins_a else 0, round(hard_cap * ratio_a))
        keep_b = hard_cap - keep_a
        synth_wins_a, synth_wins_b = keep_a, keep_b
    matches: list[H2HMatch] = []
    # Empty score = aggregate-only / synthetic rows (set-dominance checks skip).
    for _ in range(synth_wins_a):
        matches.append(H2HMatch(winner=player_a, loser=player_b, score=""))
    for _ in range(synth_wins_b):
        matches.append(H2HMatch(winner=player_b, loser=player_a, score=""))
    rate = (wins_a / meetings) if meetings else 0.0
    reason = (
        f"{source}: {wins_a}-{wins_b} ({rate:.0%} over {meetings} meetings)"
        if meetings
        else f"{source}: 0 meetings"
    )
    return H2HReport(
        player_a=player_a,
        player_b=player_b,
        source=source,
        matches=matches,
        verified=meetings >= 2,
        auto_pass=meetings < 2,
        reason=reason,
        url=url,
        meetings=meetings,
        wins_a=wins_a,
        wins_b=wins_b,
        # No per-match chronology → cannot prefer a recent window.
        recent_meetings=0,
        recent_wins_a=0,
        recent_wins_b=0,
        recent_window=max(1, int(recent_window)),
        uses_recent=False,
        last_h2h_days_ago=None,
    )


def report_from_recent_and_all_time(
    player_a: str,
    player_b: str,
    *,
    recent_matches: Sequence[H2HMatch],
    wins_a: int,
    wins_b: int,
    meetings: Optional[int] = None,
    source: str,
    url: str = "",
    recent_window: int = 10,
    lookback: int = 15,
    min_recent_for_window: int = 4,
) -> H2HReport:
    """
    Build an H2HReport that prefers a recent meeting window when available.

    When ``recent_matches`` has ≥ ``min_recent_for_window`` individual results,
    those (sorted newest-first, capped to ``recent_window``) become the primary
    ``matches`` used by strategy scoring. A wider ``lookback_matches`` slice
    (up to ``lookback``) is retained for same-day H2H loss + extended-window
    floors. All-time series totals are retained for notes / diagnostics.
    Aggregate-only fallbacks should use :func:`report_from_win_counts` instead.
    """
    wins_a = max(0, int(wins_a))
    wins_b = max(0, int(wins_b))
    all_time = int(meetings) if meetings is not None else (wins_a + wins_b)
    all_time = max(all_time, wins_a + wins_b)
    window = max(1, int(recent_window))
    lookback_n = max(window, int(lookback))
    ordered = sort_matches_newest_first(list(recent_matches))
    lookback_rows = ordered[:lookback_n]
    recent = ordered[:window]
    recent_wins_a = sum(
        1 for m in recent if selection_in_name(player_a, m.winner)
    )
    recent_wins_b = sum(
        1 for m in recent if selection_in_name(player_b, m.winner)
    )
    # Prefer counting only rows that matched either side; fall back to len.
    recent_n = recent_wins_a + recent_wins_b
    if recent_n <= 0:
        recent_n = len(recent)

    use_recent = recent_n >= min_recent_for_window
    if use_recent:
        primary = recent
        rate = recent_wins_a / recent_n if recent_n else 0.0
        reason = (
            f"{source}: recent {recent_wins_a}-{recent_wins_b} "
            f"({rate:.0%} in last {recent_n}"
            f"; all-time {wins_a}-{wins_b} / {all_time})"
        )
    else:
        # Fall back to all-time synthetic rows when chronology is too thin.
        fallback = report_from_win_counts(
            player_a,
            player_b,
            wins_a=wins_a,
            wins_b=wins_b,
            source=source,
            url=url,
            recent_window=window,
        )
        fallback.meetings = all_time
        fallback.lookback_matches = lookback_rows
        return fallback

    return H2HReport(
        player_a=player_a,
        player_b=player_b,
        source=source,
        matches=primary,
        verified=all_time >= 2 or recent_n >= 2,
        auto_pass=(all_time < 2 and recent_n < 2),
        reason=reason,
        url=url,
        meetings=all_time,
        wins_a=wins_a,
        wins_b=wins_b,
        recent_meetings=recent_n,
        recent_wins_a=recent_wins_a,
        recent_wins_b=recent_wins_b,
        recent_window=window,
        uses_recent=True,
        last_h2h_days_ago=compute_last_h2h_days_ago(primary),
        lookback_matches=lookback_rows,
    )


_OGTT_CARD_RE = re.compile(
    r"(?P<sur_a>[A-Za-zÀ-ž][A-Za-zÀ-ž'\-]*)\s+"
    r"(?P<giv_a>[A-Za-zÀ-ž][A-Za-zÀ-ž'\-]*)\s+"
    r"wins\s+(?P<wins_a>\d+)\s*/\s*(?P<meet_a>\d+)\s+"
    r"(?:sweeps\s+\d+\s*/\s*\d+\s+)?"
    r"(?P<sur_b>[A-Za-zÀ-ž][A-Za-zÀ-ž'\-]*)\s+"
    r"(?P<giv_b>[A-Za-zÀ-ž][A-Za-zÀ-ž'\-]*)\s+"
    r"wins\s+(?P<wins_b>\d+)\s*/\s*(?P<meet_b>\d+)",
    re.IGNORECASE,
)

_OGTT_HREF_RE = re.compile(
    r"https?://ogtabletennis\.com/matches/([a-z0-9\-]+)-vs-([a-z0-9\-]+)",
    re.IGNORECASE,
)


def parse_ogtt_matches_listing(text: str) -> list[OgttBoardCard]:
    """
    Parse rendered ogtabletennis.com/matches body text / HTML for H2H cards.

    Cards look like::

        Sulkowski Karol wins 24/49 sweeps 6/49
        Mugowski Arkadiusz wins 25/49 …
    """
    if not text:
        return []
    # Prefer plain text; if HTML slipped in, strip tags lightly.
    if "<" in text and "wins" not in text[:1000]:
        soup = BeautifulSoup(text, "lxml")
        text = soup.get_text(" ", strip=True)
    # Normalize whitespace for regex
    flat = re.sub(r"\s+", " ", text)

    href_pairs: list[tuple[str, str, str]] = []
    for m in _OGTT_HREF_RE.finditer(text):
        href_pairs.append((m.group(0), m.group(1).lower(), m.group(2).lower()))

    cards: list[OgttBoardCard] = []
    for m in _OGTT_CARD_RE.finditer(flat):
        wins_a = int(m.group("wins_a"))
        wins_b = int(m.group("wins_b"))
        meet_a = int(m.group("meet_a"))
        meet_b = int(m.group("meet_b"))
        meetings = max(meet_a, meet_b, wins_a + wins_b)
        sur_a = m.group("sur_a")
        giv_a = m.group("giv_a")
        sur_b = m.group("sur_b")
        giv_b = m.group("giv_b")
        slug_a = surname_first_slug(f"{sur_a}, {giv_a}")
        slug_b = surname_first_slug(f"{sur_b}, {giv_b}")
        url = ""
        for href, ha, hb in href_pairs:
            if {ha, hb} == {slug_a, slug_b}:
                url = href
                break
        if not url:
            url = (
                f"https://ogtabletennis.com/matches/{slug_a}-vs-{slug_b}"
            )
        cards.append(
            OgttBoardCard(
                url=url,
                surname_a=sur_a,
                given_a=giv_a,
                wins_a=wins_a,
                meetings=meetings,
                surname_b=sur_b,
                given_b=giv_b,
                wins_b=wins_b,
                raw_text=m.group(0),
            )
        )
    return cards


def find_ogtt_card(
    cards: list[OgttBoardCard], player_a: str, player_b: str
) -> Optional[OgttBoardCard]:
    """Match a board card to a SportyBet fixture by folded surname tokens."""
    sa = surname_token(player_a)
    sb = surname_token(player_b)
    if not sa or not sb:
        return None
    for card in cards:
        ca = fold_ascii(card.surname_a)
        cb = fold_ascii(card.surname_b)
        if {ca, cb} == {sa, sb}:
            return card
    # Fallback: token intersection on full names
    for card in cards:
        if names_match(f"{card.given_a} {card.surname_a}", player_a) and names_match(
            f"{card.given_b} {card.surname_b}", player_b
        ):
            return card
        if names_match(f"{card.given_a} {card.surname_a}", player_b) and names_match(
            f"{card.given_b} {card.surname_b}", player_a
        ):
            return card
    return None


def card_to_report(
    card: OgttBoardCard,
    player_a: str,
    player_b: str,
    *,
    lookback: int = 15,
    recent_window: int = 10,
) -> H2HReport:
    """Map an ogtt board card onto SportyBet-ordered player_a/player_b."""
    # Decide which card side is player_a
    card_a_is_player_a = names_match(card.name_a, player_a) or fold_ascii(
        card.surname_a
    ) == surname_token(player_a)
    if card_a_is_player_a:
        wins_a, wins_b = card.wins_a, card.wins_b
    else:
        wins_a, wins_b = card.wins_b, card.wins_a
    return report_from_win_counts(
        player_a,
        player_b,
        wins_a=wins_a,
        wins_b=wins_b,
        source="ogtabletennis",
        url=card.url,
        lookback=lookback,
        recent_window=recent_window,
    )


# ---------------------------------------------------------------------------
# pongdata.com — plain HTTP H2H + today's set scorelines
# ---------------------------------------------------------------------------

_PONGDATA_TODAY_JSON_RE = re.compile(
    r'\\"t\\":(?P<t>\d+),'
    r'\\"a\\":\\"(?P<a>[^\\"]+)\\",'
    r'\\"b\\":\\"(?P<b>[^\\"]+)\\",'
    r'\\"meetings\\":(?P<meetings>\d+),'
    r'\\"live\\":(?P<live>true|false),'
    r'\\"href\\":(?:null|\\"(?P<href>[^\\"]+)\\")',
)

_PONGDATA_H2H_HREF_RE = re.compile(
    r"/players/h2h/([a-z0-9\-]+)-vs-([a-z0-9\-]+)", re.IGNORECASE
)

# Player directory RSC payload: {"n":"Grzegorz Mucha","a":"Mucha G.","s":"mucha-g-…"}
_PONGDATA_PLAYER_JSON_RE = re.compile(
    r'\\"n\\":\\"(?P<n>[^\\"]+)\\"'
    r'(?:,\\"a\\":\\"(?P<a>[^\\"]*)\\")?'
    r',\\"s\\":\\"(?P<s>[a-z0-9\-]+)\\"',
)
_PONGDATA_PLAYER_ANCHOR_RE = re.compile(
    r'href="/players/([a-z0-9\-]+)"[^>]*>([^<]+)</a>',
    re.IGNORECASE,
)

_PONGDATA_SERIES_LEADS_RE = re.compile(
    r"([A-Za-zÀ-ž][A-Za-zÀ-ž'\.\-\s]*?)\s+leads\s+(\d+)[–\-](\d+)",
    re.IGNORECASE,
)
_PONGDATA_SERIES_LEVEL_RE = re.compile(
    r"Level(?:\s+at)?\s+(\d+)[–\-](\d+)",
    re.IGNORECASE,
)
_PONGDATA_SERIES_TIED_RE = re.compile(
    r"(?:series\s+is\s+)?tied\s+(\d+)[–\-](\d+)",
    re.IGNORECASE,
)
_PONGDATA_SCORE_RE = re.compile(r"(\d)\s*[–\-]\s*(\d)")


@dataclass(frozen=True)
class PongdataFixture:
    """One fixture from ``pongdata.com/today`` (Given Family names)."""

    name_a: str
    name_b: str
    meetings: int
    href: Optional[str] = None
    live: bool = False
    player_id_a: Optional[str] = None
    player_id_b: Optional[str] = None
    kickoff_ts: Optional[int] = None


@dataclass(frozen=True)
class PongdataPlayerRef:
    """One player from ``pongdata.com/players`` (directory / search index)."""

    name: str
    slug: str
    abbr: str = ""


@dataclass(frozen=True)
class PongdataScoreline:
    """One finished match from a pongdata player ``/matches`` page."""

    player: str
    opponent: str
    score_player: int
    score_opponent: int
    match_date: date
    player_id: str = ""
    # Stable page order (0 = earliest row on today's list).
    match_order: int = 0


@dataclass(frozen=True)
class SameDayForm:
    """
    Player-level same-day W–L across all opponents (not just this H2H).

    ``status``:
    - ``verified`` — PongData player matches were fetched successfully
      (including a genuine empty / 0-0 first-match-of-day result)
    - ``unknown`` — player id / matches page could not be resolved cleanly
    """

    player: str
    wins: int = 0
    losses: int = 0
    status: str = "unknown"  # verified | unknown

    @property
    def meetings(self) -> int:
        return self.wins + self.losses

    @property
    def net(self) -> int:
        return self.wins - self.losses

    @property
    def verified(self) -> bool:
        return self.status == "verified"


def same_day_form_from_scorelines(
    rows: Sequence[PongdataScoreline],
    player: str,
    *,
    status: str = "verified",
) -> SameDayForm:
    """Aggregate W–L from today's finished PongData scorelines for ``player``."""
    wins = 0
    losses = 0
    for row in rows:
        if row.score_player > row.score_opponent:
            wins += 1
        elif row.score_player < row.score_opponent:
            losses += 1
    return SameDayForm(
        player=player, wins=wins, losses=losses, status=status
    )


def _assign_pongdata_ids(
    name_a: str, name_b: str, id1: str, id2: str
) -> tuple[Optional[str], Optional[str]]:
    """Map H2H href player ids onto name_a / name_b via surname slug prefix."""
    sa = surname_token(name_a)
    sb = surname_token(name_b)
    s1 = (id1.split("-")[0] if id1 else "").lower()
    s2 = (id2.split("-")[0] if id2 else "").lower()
    id_a: Optional[str] = None
    id_b: Optional[str] = None
    if sa and s1 == sa:
        id_a = id1
    elif sa and s2 == sa:
        id_a = id2
    if sb and s1 == sb:
        id_b = id1
    elif sb and s2 == sb:
        id_b = id2
    if id_a is None and id_b is None:
        return id1, id2
    if id_a is None:
        id_a = id2 if id_b == id1 else id1
    if id_b is None:
        id_b = id2 if id_a == id1 else id1
    return id_a, id_b


def parse_pongdata_today(html: str) -> list[PongdataFixture]:
    """Parse the Next.js payload embedded in ``pongdata.com/today``."""
    if not html:
        return []
    fixtures: list[PongdataFixture] = []
    seen: set[tuple[str, str, int]] = set()
    for m in _PONGDATA_TODAY_JSON_RE.finditer(html):
        name_a = m.group("a").strip()
        name_b = m.group("b").strip()
        meetings = int(m.group("meetings"))
        live = m.group("live") == "true"
        href = m.group("href") or None
        kickoff = int(m.group("t"))
        key = (name_a.lower(), name_b.lower(), kickoff)
        if key in seen:
            continue
        seen.add(key)
        id_a = id_b = None
        if href:
            hm = _PONGDATA_H2H_HREF_RE.search(href)
            if hm:
                id_a, id_b = _assign_pongdata_ids(
                    name_a, name_b, hm.group(1), hm.group(2)
                )
        fixtures.append(
            PongdataFixture(
                name_a=name_a,
                name_b=name_b,
                meetings=meetings,
                href=href,
                live=live,
                player_id_a=id_a,
                player_id_b=id_b,
                kickoff_ts=kickoff,
            )
        )
    return fixtures


def _pongdata_fixture_rank(fix: PongdataFixture) -> tuple[int, int, int]:
    """Prefer rows with an H2H href and a usable meeting count."""
    return (
        1 if fix.href else 0,
        1 if fix.meetings >= 2 else 0,
        int(fix.meetings or 0),
    )


def find_pongdata_fixture(
    fixtures: Sequence[PongdataFixture], player_a: str, player_b: str
) -> Optional[PongdataFixture]:
    """Match a SportyBet fixture to a pongdata board entry.

    When the same pair appears multiple times (null-href vs linked rows),
    prefer the entry with an H2H ``href`` and the richest meeting count.
    """
    matches: list[PongdataFixture] = []
    for fix in fixtures:
        if names_match(fix.name_a, player_a) and names_match(fix.name_b, player_b):
            matches.append(fix)
            continue
        if names_match(fix.name_a, player_b) and names_match(fix.name_b, player_a):
            matches.append(fix)
    if not matches:
        # Surname-only fallback when given names differ slightly
        sa, sb = surname_token(player_a), surname_token(player_b)
        if not sa or not sb:
            return None
        for fix in fixtures:
            fa, fb = surname_token(fix.name_a), surname_token(fix.name_b)
            if {fa, fb} == {sa, sb}:
                matches.append(fix)
    if not matches:
        return None
    return max(matches, key=_pongdata_fixture_rank)


def parse_pongdata_players(html: str) -> list[PongdataPlayerRef]:
    """Parse the player directory / search index embedded in ``/players``."""
    if not html:
        return []
    out: list[PongdataPlayerRef] = []
    seen: set[str] = set()
    for m in _PONGDATA_PLAYER_JSON_RE.finditer(html):
        slug = (m.group("s") or "").strip().lower()
        name = (m.group("n") or "").strip()
        abbr = (m.group("a") or "").strip()
        if not slug or not name or slug in seen:
            continue
        seen.add(slug)
        out.append(PongdataPlayerRef(name=name, slug=slug, abbr=abbr))
    for m in _PONGDATA_PLAYER_ANCHOR_RE.finditer(html):
        slug = (m.group(1) or "").strip().lower()
        name = (m.group(2) or "").strip()
        if not slug or not name or slug in seen:
            continue
        if slug in {"leagues", "results", "search", "h2h"}:
            continue
        seen.add(slug)
        out.append(PongdataPlayerRef(name=name, slug=slug))
    return out


def _given_initial(name: str) -> str:
    sur = surname_token(name)
    tokens = [t for t in name_tokens(name) if t and t != sur]
    return tokens[0][:1] if tokens else ""


def resolve_pongdata_player_slug(
    players: Sequence[PongdataPlayerRef], player_name: str
) -> Optional[str]:
    """Resolve a SportyBet name to a pongdata player slug via the directory."""
    if not player_name or not players:
        return None
    for player in players:
        if names_match(player.name, player_name):
            return player.slug
    sur = surname_token(player_name)
    initial = _given_initial(player_name)
    if not sur:
        return None
    for player in players:
        if surname_token(player.name) != sur:
            continue
        if initial and _given_initial(player.name) == initial:
            return player.slug
        parts = player.slug.split("-")
        if initial and len(parts) >= 2 and parts[0] == sur and parts[1] == initial:
            return player.slug
    return None


def build_pongdata_h2h_hrefs(slug_a: str, slug_b: str) -> list[str]:
    """Return both H2H path orientations for a slug pair."""
    a = (slug_a or "").strip().strip("/")
    b = (slug_b or "").strip().strip("/")
    if not a or not b or a == b:
        return []
    return [
        f"/players/h2h/{a}-vs-{b}",
        f"/players/h2h/{b}-vs-{a}",
    ]


def parse_pongdata_h2h_series(
    html: str, player_a: str, player_b: str
) -> Optional[tuple[int, int, int]]:
    """
    Parse win counts from a pongdata H2H page.

    Returns ``(wins_a, wins_b, meetings)`` in SportyBet player_a/player_b order,
    or None when the series cannot be read.
    """
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    series_text = ""
    meetings_text = ""
    for row in soup.select("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
        if len(cells) < 2:
            continue
        label = fold_ascii(cells[0])
        if label == "series":
            series_text = cells[1]
        elif label == "meetings":
            meetings_text = cells[1]
    if not series_text:
        meta = soup.find("meta", attrs={"name": "description"})
        if meta and meta.get("content"):
            series_text = meta["content"]
    if not series_text:
        series_text = soup.get_text(" ", strip=True)

    meetings = 0
    if meetings_text and meetings_text.isdigit():
        meetings = int(meetings_text)

    level = _PONGDATA_SERIES_LEVEL_RE.search(series_text)
    if level:
        left, right = int(level.group(1)), int(level.group(2))
        meetings = meetings or (left + right)
        return left, right, meetings

    tied = _PONGDATA_SERIES_TIED_RE.search(series_text)
    if tied:
        left, right = int(tied.group(1)), int(tied.group(2))
        meetings = meetings or (left + right)
        return left, right, meetings

    leads = _PONGDATA_SERIES_LEADS_RE.search(series_text)
    if not leads:
        return None
    leader = leads.group(1).strip()
    lead_n, trail_n = int(leads.group(2)), int(leads.group(3))
    meetings = meetings or (lead_n + trail_n)
    if names_match(leader, player_a) or surname_token(leader) == surname_token(
        player_a
    ):
        return lead_n, trail_n, meetings
    if names_match(leader, player_b) or surname_token(leader) == surname_token(
        player_b
    ):
        return trail_n, lead_n, meetings
    # Ambiguous leader label — keep order as written relative to page title.
    return lead_n, trail_n, meetings


def parse_pongdata_h2h_meetings(
    html: str,
    player_a: str,
    player_b: str,
    *,
    limit: Optional[int] = None,
) -> list[H2HMatch]:
    """
    Parse the newest-first ``List of meetings`` table on a pongdata H2H page.

    Columns: Date | Winner | Sets | Score. Winner is the display name of the
    match winner (Given Family). Returns SportyBet-ordered winner/loser names
    when the winner matches player_a / player_b; otherwise keeps the page name.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    out: list[H2HMatch] = []
    for table in soup.select("table"):
        headers = [
            fold_ascii(c.get_text(" ", strip=True))
            for c in table.find_all("th")
        ]
        if not headers or "date" not in headers or "winner" not in headers:
            continue
        for tr in table.select("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
            if len(cells) < 2:
                continue
            date_s = cells[0].strip()
            winner_raw = cells[1].strip()
            score = cells[3].strip() if len(cells) >= 4 else (
                cells[2].strip() if len(cells) >= 3 else ""
            )
            score = score.replace("–", "-").replace("—", "-")
            score = re.sub(r"\s+", "", score)
            if not winner_raw:
                continue
            # Skip header-like rows that slipped into td cells.
            if fold_ascii(date_s) == "date" or fold_ascii(winner_raw) == "winner":
                continue
            if names_match(winner_raw, player_a) or surname_token(
                winner_raw
            ) == surname_token(player_a):
                winner, loser = player_a, player_b
            elif names_match(winner_raw, player_b) or surname_token(
                winner_raw
            ) == surname_token(player_b):
                winner, loser = player_b, player_a
            else:
                # Unknown third label — keep page winner, opponent unknown.
                winner, loser = winner_raw, player_b
                if names_match(winner_raw, player_b):
                    loser = player_a
            out.append(
                H2HMatch(
                    winner=winner,
                    loser=loser,
                    score=score or "3-1",
                    date=date_s or None,
                )
            )
        if out:
            break
    out = sort_matches_newest_first(out)
    if limit is not None and limit > 0:
        return out[:limit]
    return out


def parse_pongdata_player_matches(
    html: str,
    *,
    player_name: str,
    player_id: str = "",
    on_date: Optional[date] = None,
) -> list[PongdataScoreline]:
    """Parse set scorelines from ``/players/<id>/matches`` (today's rows by default)."""
    if not html:
        return []
    target = on_date or date.today()
    soup = BeautifulSoup(html, "lxml")
    out: list[PongdataScoreline] = []
    for tr in soup.select("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) < 3:
            continue
        date_cell, opp_cell, score_cell = cells[0], cells[1], cells[2]
        if fold_ascii(date_cell) in {"date", ""}:
            continue
        try:
            match_day = datetime.strptime(date_cell.strip(), "%b %d, %Y").date()
        except ValueError:
            continue
        if match_day != target:
            continue
        score_m = _PONGDATA_SCORE_RE.search(score_cell.replace("<!-- -->", ""))
        if not score_m:
            continue
        sp, so = int(score_m.group(1)), int(score_m.group(2))
        # Opponent cell starts with the player link text before grade/set crumbs.
        opponent = re.split(r"\s+[A-Z][+\-−]?\s+", opp_cell, maxsplit=1)[0].strip()
        opponent = re.sub(r"\s+\d+-\d+(?:\s+\d+-\d+)*\s*$", "", opponent).strip()
        if not opponent:
            continue
        out.append(
            PongdataScoreline(
                player=player_name,
                opponent=opponent,
                score_player=sp,
                score_opponent=so,
                match_date=match_day,
                player_id=player_id,
                match_order=len(out),
            )
        )
    return out


def resolve_pongdata_player_id(
    fixtures: Sequence[PongdataFixture], player_name: str
) -> Optional[str]:
    """Resolve a SportyBet / Given-Family name to a pongdata player id via boards."""
    for fix in fixtures:
        if names_match(fix.name_a, player_name) and fix.player_id_a:
            return fix.player_id_a
        if names_match(fix.name_b, player_name) and fix.player_id_b:
            return fix.player_id_b
    return None


def merge_pongdata_fixtures(
    *groups: Sequence[PongdataFixture],
) -> list[PongdataFixture]:
    """Deduplicate board fixtures, keeping the richest href/meetings row."""
    best: dict[tuple[str, str, int], PongdataFixture] = {}
    order: list[tuple[str, str, int]] = []
    for group in groups:
        for fix in group:
            key = (
                fix.name_a.lower(),
                fix.name_b.lower(),
                int(fix.kickoff_ts or 0),
            )
            prev = best.get(key)
            if prev is None:
                best[key] = fix
                order.append(key)
                continue
            if _pongdata_fixture_rank(fix) > _pongdata_fixture_rank(prev):
                best[key] = fix
    return [best[k] for k in order]


def _parse_score_pairs(text: str) -> list[tuple[str, str, str]]:
    """Extract (left, right, score) triples from free text where possible."""
    results: list[tuple[str, str, str]] = []
    score_re = re.compile(
        r"([A-Za-z][A-Za-z\.\-\s]{1,40}?)\s+(\d)\s*[-:]\s*(\d)\s+([A-Za-z][A-Za-z\.\-\s]{1,40})"
    )
    for m in score_re.finditer(text):
        left, sa, sb, right = m.group(1).strip(), m.group(2), m.group(3), m.group(4).strip()
        score = f"{sa}-{sb}"
        if int(sa) > int(sb):
            results.append((left, right, score))
        else:
            results.append((right, left, f"{sb}-{sa}"))
    return results


def parse_h2h_html(html: str, player_a: str, player_b: str, source: str) -> H2HReport:
    soup = BeautifulSoup(html, "lxml")
    text = soup.get_text(" ", strip=True)
    matches: list[H2HMatch] = []

    for winner, loser, score in _parse_score_pairs(text):
        matches.append(H2HMatch(winner=winner, loser=loser, score=score))

    for row in soup.select("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        joined = " ".join(cells)
        score_m = re.search(r"(\d)\s*[-:]\s*(\d)", joined)
        if not score_m:
            continue
        sa, sb = int(score_m.group(1)), int(score_m.group(2))
        lower = fold_ascii(joined)
        a_sur = surname_token(player_a)
        b_sur = surname_token(player_b)
        if not (a_sur and b_sur and a_sur in lower and b_sur in lower):
            continue
        if sa == sb:
            continue
        if sa > sb:
            winner, loser = player_a, player_b
            if lower.find(b_sur) < lower.find(a_sur):
                winner, loser = player_b, player_a
            matches.append(H2HMatch(winner=winner, loser=loser, score=f"{sa}-{sb}"))
        else:
            matches.append(
                H2HMatch(winner=player_b, loser=player_a, score=f"{sb}-{sa}")
            )

    seen: set[tuple[str, str, str]] = set()
    unique: list[H2HMatch] = []
    for m in matches:
        key = (m.winner.lower(), m.loser.lower(), m.score)
        if key in seen:
            continue
        seen.add(key)
        unique.append(m)

    return H2HReport(
        player_a=player_a,
        player_b=player_b,
        source=source,
        matches=unique[:15],
        verified=True,
        auto_pass=False,
        reason="",
    )


_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

_OGTT_MATCHES_BOARD = "https://ogtabletennis.com/matches"


def _copy_h2h_report(
    cached: H2HReport,
    *,
    player_a: str,
    player_b: str,
) -> H2HReport:
    """Shallow-copy a cached report onto a (possibly swapped) SportyBet order."""
    same_order = names_match(cached.player_a, player_a) or (
        surname_token(cached.player_a) == surname_token(player_a)
        and surname_token(cached.player_b) == surname_token(player_b)
    )
    if same_order:
        wins_a, wins_b = cached.wins_a, cached.wins_b
        recent_a, recent_b = cached.recent_wins_a, cached.recent_wins_b
    else:
        wins_a, wins_b = cached.wins_b, cached.wins_a
        recent_a, recent_b = cached.recent_wins_b, cached.recent_wins_a
    return H2HReport(
        player_a=player_a,
        player_b=player_b,
        source=cached.source,
        matches=list(cached.matches),
        verified=cached.verified,
        auto_pass=cached.auto_pass,
        reason=cached.reason,
        url=cached.url,
        meetings=cached.meetings,
        wins_a=wins_a,
        wins_b=wins_b,
        recent_meetings=cached.recent_meetings,
        recent_wins_a=recent_a,
        recent_wins_b=recent_b,
        recent_window=cached.recent_window,
        uses_recent=cached.uses_recent,
        last_h2h_days_ago=cached.last_h2h_days_ago,
        lookback_matches=list(cached.lookback_matches),
    )


def bind_selection_reason(report: H2HReport, selection: str) -> H2HReport:
    """Rewrite ``report.reason`` for a SportyBet selection (side-specific note)."""
    if not (selection and report.verified and not report.auto_pass):
        return report
    wins = sum(
        1 for m in report.matches if selection_in_name(selection, m.winner)
    )
    losses = sum(
        1 for m in report.matches if selection_in_name(selection, m.loser)
    )
    meetings = wins + losses or report.match_count
    rate = wins / meetings if meetings else 0.0

    # All-time W-L for the selection (when aggregates are known).
    if report.meetings > 0 and (report.wins_a + report.wins_b) > 0:
        if selection_in_name(selection, report.player_a) or names_match(
            selection, report.player_a
        ):
            all_w, all_l = report.wins_a, report.wins_b
        elif selection_in_name(selection, report.player_b) or names_match(
            selection, report.player_b
        ):
            all_w, all_l = report.wins_b, report.wins_a
        else:
            all_w = all_l = None
    else:
        all_w = all_l = None

    if report.uses_recent and report.recent_meetings > 0:
        if (
            all_w is not None
            and all_l is not None
            and report.meetings > report.recent_meetings
        ):
            report.reason = (
                f"{report.source}: recent {wins}-{losses} "
                f"({rate:.0%} in last {meetings}; "
                f"all-time {all_w}-{all_l} / {report.meetings})"
            )
        else:
            report.reason = (
                f"{report.source}: {wins}-{losses} "
                f"({rate:.0%} over {meetings} meetings)"
            )
    else:
        report.reason = (
            f"{report.source}: {wins}-{losses} "
            f"({rate:.0%} over {meetings} meetings)"
        )
    return report


class H2HClient:
    def __init__(
        self,
        *,
        primary_base: str,
        secondary_base: str,
        tertiary_base: str = "https://scores24.live/en/table-tennis/h2h",
        pongdata_base: str = "https://pongdata.com",
        lookback: int = 15,
        recent_window: int = 10,
        timeout: float = 8.0,
        client: Optional[httpx.Client] = None,
        browser_fetch: Optional[BrowserFetchFn] = None,
        rendered_fetch: Optional[RenderedFetchFn] = None,
        slug_cache_path: Optional[Path | str] = None,
    ) -> None:
        self.primary_base = primary_base
        self.secondary_base = secondary_base
        self.tertiary_base = tertiary_base
        self.pongdata_base = (pongdata_base or "https://pongdata.com").rstrip("/")
        self.lookback = lookback
        self.recent_window = max(1, int(recent_window))
        self._owns_client = client is None
        self.client = client or httpx.Client(
            timeout=timeout,
            headers=dict(_DEFAULT_HEADERS),
            follow_redirects=True,
        )
        self.browser_fetch = browser_fetch
        self.rendered_fetch = rendered_fetch
        self.slug_cache_path = (
            Path(slug_cache_path) if slug_cache_path is not None else None
        )
        self._cache: dict[str, H2HReport] = {}
        self._ogtt_board: Optional[list[OgttBoardCard]] = None
        self._ogtt_board_status: str = "not_loaded"
        self._pongdata_today: Optional[list[PongdataFixture]] = None
        self._pongdata_today_status: str = "not_loaded"
        self._pongdata_tomorrow: Optional[list[PongdataFixture]] = None
        self._pongdata_tomorrow_status: str = "not_loaded"
        self._pongdata_players: Optional[list[PongdataPlayerRef]] = None
        self._pongdata_players_status: str = "not_loaded"
        self._pongdata_player_cache: dict[str, list[PongdataScoreline]] = {}
        self._failures: dict[str, list[str]] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> "H2HClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def set_browser_fetch(self, fn: Optional[BrowserFetchFn]) -> None:
        """Attach / clear a Playwright request-context fetcher mid-scan."""
        self.browser_fetch = fn
        logger.info(
            "H2H browser_fetch %s",
            "attached" if fn is not None else "cleared",
        )

    def set_rendered_fetch(self, fn: Optional[RenderedFetchFn]) -> None:
        """Attach / clear a Playwright page.goto rendered-text fetcher."""
        self.rendered_fetch = fn
        logger.info(
            "H2H rendered_fetch %s",
            "attached" if fn is not None else "cleared",
        )

    def clear_cache(self) -> None:
        self._cache.clear()
        self._ogtt_board = None
        self._ogtt_board_status = "not_loaded"
        self._pongdata_today = None
        self._pongdata_today_status = "not_loaded"
        self._pongdata_tomorrow = None
        self._pongdata_tomorrow_status = "not_loaded"
        self._pongdata_players = None
        self._pongdata_players_status = "not_loaded"
        self._pongdata_player_cache.clear()

    def _fetch(self, url: str) -> Optional[str]:
        """
        Best-effort GET. 403/429/5xx/timeouts return None without raising so
        Scan Now never crashes on blocked H2H sources.

        When raw httpx is blocked, retries via ``browser_fetch`` (Playwright
        request context with real Chromium headers/cookies) if configured.
        """
        html = self._fetch_httpx(url)
        if html is not None:
            return html
        if self.browser_fetch is not None:
            try:
                html = self.browser_fetch(url)
            except Exception as exc:
                logger.info("Browser H2H fetch raised for %s: %s", url, exc)
                html = None
            if html:
                return html
        return None

    def _fetch_httpx(self, url: str) -> Optional[str]:
        try:
            resp = self.client.get(url)
            if resp.status_code in {403, 404, 429, 503}:
                logger.info(
                    "H2H fetch %s → HTTP %s (treating as unavailable)",
                    url,
                    resp.status_code,
                )
                return None
            if resp.status_code >= 400:
                logger.info(
                    "H2H fetch %s → HTTP %s (treating as unavailable)",
                    url,
                    resp.status_code,
                )
                return None
            body = resp.text or ""
            lower = body.lower()
            if "just a moment" in lower or "cf-browser-verification" in lower:
                logger.info("H2H fetch %s → Cloudflare challenge (unavailable)", url)
                return None
            return body
        except httpx.TimeoutException as exc:
            logger.info("H2H fetch timeout for %s: %s", url, exc)
            return None
        except httpx.HTTPError as exc:
            logger.info("H2H fetch error for %s: %s", url, exc)
            return None

    def _note_failure(self, key: str, source: str, detail: str) -> None:
        self._failures.setdefault(key, []).append(f"{source}: {detail}")

    def _load_ogtt_board(self) -> list[OgttBoardCard]:
        if self._ogtt_board is not None:
            return self._ogtt_board

        text: Optional[str] = None
        # Prefer rendered Playwright navigation (JS board).
        if self.rendered_fetch is None:
            logger.warning(
                "ogtt board: rendered_fetch not attached "
                "(web/service and runner must wire driver.fetch_rendered_page)"
            )
            if self._ogtt_board_status == "not_loaded":
                self._ogtt_board_status = "no_rendered_fetcher"
        else:
            try:
                text = self.rendered_fetch(_OGTT_MATCHES_BOARD)
                if not text:
                    # Prefer driver-reported detail when available.
                    detail = getattr(
                        self.rendered_fetch,
                        "__self__",
                        None,
                    )
                    err = getattr(detail, "last_rendered_fetch_error", None)
                    if err:
                        self._ogtt_board_status = f"rendered_empty:{err}"
                        logger.warning(
                            "ogtt rendered board returned empty (%s)", err
                        )
                    elif self._ogtt_board_status == "not_loaded":
                        self._ogtt_board_status = "rendered_empty"
            except Exception as exc:
                logger.warning("ogtt rendered board fetch failed: %s", exc)
                text = None
                self._ogtt_board_status = f"rendered_error:{exc}"

        if not text:
            # Last resort: raw/browser request context (usually CF-blocked shell).
            text = self._fetch(_OGTT_MATCHES_BOARD)

        if not text:
            self._ogtt_board = []
            if self._ogtt_board_status == "not_loaded":
                self._ogtt_board_status = "unavailable"
            return self._ogtt_board

        cards = parse_ogtt_matches_listing(text)
        self._ogtt_board = cards
        self._ogtt_board_status = f"ok:{len(cards)}" if cards else "empty"
        logger.info(
            "ogtt matches board loaded: %s cards (%s)",
            len(cards),
            self._ogtt_board_status,
        )
        return cards

    def fetch_ogtt_board(
        self, player_a: str, player_b: str, *, key: str
    ) -> Optional[H2HReport]:
        cards = self._load_ogtt_board()
        if not cards:
            self._note_failure(key, "ogtabletennis", f"board {self._ogtt_board_status}")
            return None
        card = find_ogtt_card(cards, player_a, player_b)
        if card is None:
            self._note_failure(key, "ogtabletennis", "not found on matches board")
            return None
        return card_to_report(
            card,
            player_a,
            player_b,
            lookback=self.lookback,
            recent_window=self.recent_window,
        )

    def _load_pongdata_board(
        self, path: str
    ) -> tuple[list[PongdataFixture], str]:
        """Fetch and parse a pongdata schedule board (``/today``, ``/tomorrow``)."""
        url = f"{self.pongdata_base}/{path.lstrip('/')}"
        html = self._fetch_httpx(url)
        if not html:
            return [], "unavailable"
        fixtures = parse_pongdata_today(html)
        status = f"ok:{len(fixtures)}" if fixtures else "empty"
        logger.info("pongdata /%s loaded: %s fixtures (%s)", path, len(fixtures), status)
        return fixtures, status

    def _load_pongdata_today(self) -> list[PongdataFixture]:
        if self._pongdata_today is not None:
            return self._pongdata_today
        fixtures, status = self._load_pongdata_board("today")
        self._pongdata_today = fixtures
        self._pongdata_today_status = status
        if status == "unavailable":
            logger.warning("pongdata /today unavailable")
        return fixtures

    def _load_pongdata_tomorrow(self) -> list[PongdataFixture]:
        """Chicago-date boundary fallback. Soft-fails when ``/tomorrow`` is absent."""
        if self._pongdata_tomorrow is not None:
            return self._pongdata_tomorrow
        fixtures, status = self._load_pongdata_board("tomorrow")
        self._pongdata_tomorrow = fixtures
        self._pongdata_tomorrow_status = status
        return fixtures

    def _pongdata_boards(self) -> list[PongdataFixture]:
        return merge_pongdata_fixtures(
            self._load_pongdata_today(),
            self._load_pongdata_tomorrow(),
        )

    def _read_slug_file_cache(self) -> Optional[list[PongdataPlayerRef]]:
        path = self.slug_cache_path
        if path is None or not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.info("pongdata slug cache unreadable (%s): %s", path, exc)
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("day") != date.today().isoformat():
            return None
        rows = payload.get("players") or []
        out: list[PongdataPlayerRef] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            slug = str(row.get("slug") or "").strip().lower()
            abbr = str(row.get("abbr") or "").strip()
            if name and slug:
                out.append(PongdataPlayerRef(name=name, slug=slug, abbr=abbr))
        return out or None

    def _write_slug_file_cache(self, players: Sequence[PongdataPlayerRef]) -> None:
        path = self.slug_cache_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "day": date.today().isoformat(),
                "players": [
                    {"name": p.name, "slug": p.slug, "abbr": p.abbr} for p in players
                ],
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError as exc:
            logger.info("pongdata slug cache write failed (%s): %s", path, exc)

    def _load_pongdata_players(self) -> list[PongdataPlayerRef]:
        if self._pongdata_players is not None:
            return self._pongdata_players
        cached = self._read_slug_file_cache()
        if cached is not None:
            self._pongdata_players = cached
            self._pongdata_players_status = f"cache:{len(cached)}"
            logger.info(
                "pongdata player directory loaded from day cache: %s",
                len(cached),
            )
            return cached
        url = f"{self.pongdata_base}/players"
        html = self._fetch_httpx(url)
        if not html:
            self._pongdata_players = []
            self._pongdata_players_status = "unavailable"
            logger.warning("pongdata /players unavailable")
            return self._pongdata_players
        players = parse_pongdata_players(html)
        self._pongdata_players = players
        self._pongdata_players_status = (
            f"ok:{len(players)}" if players else "empty"
        )
        if players:
            self._write_slug_file_cache(players)
        logger.info(
            "pongdata /players loaded: %s (%s)",
            len(players),
            self._pongdata_players_status,
        )
        return players

    def _resolve_pongdata_slug(
        self, player_name: str, boards: Sequence[PongdataFixture]
    ) -> Optional[str]:
        """Resolve a player slug from board hrefs first, then the directory."""
        from_board = resolve_pongdata_player_id(boards, player_name)
        if from_board:
            return from_board
        return resolve_pongdata_player_slug(
            self._load_pongdata_players(), player_name
        )

    def _report_from_pongdata_h2h_html(
        self,
        html: str,
        player_a: str,
        player_b: str,
        *,
        url: str,
    ) -> tuple[Optional[H2HReport], str]:
        """Parse a pongdata H2H page into a report, or return an error detail."""
        parsed = parse_pongdata_h2h_series(html, player_a, player_b)
        if parsed is None:
            return None, "series unparseable"
        wins_a, wins_b, meetings = parsed
        if meetings < 2 or wins_a + wins_b < 2:
            return None, f"thin sample ({meetings} meetings)"
        # Pull the wider lookback (typically 15) so same-day + extended-window
        # gates can see beyond a cherry-picked last-10 slice.
        fetch_limit = max(self.recent_window, self.lookback)
        recent_matches = parse_pongdata_h2h_meetings(
            html,
            player_a,
            player_b,
            limit=fetch_limit,
        )
        if len(recent_matches) >= 4:
            report = report_from_recent_and_all_time(
                player_a,
                player_b,
                recent_matches=recent_matches,
                wins_a=wins_a,
                wins_b=wins_b,
                meetings=meetings,
                source="pongdata",
                url=url,
                recent_window=self.recent_window,
                lookback=self.lookback,
            )
        else:
            report = report_from_win_counts(
                player_a,
                player_b,
                wins_a=wins_a,
                wins_b=wins_b,
                source="pongdata",
                url=url,
                lookback=self.lookback,
                recent_window=self.recent_window,
            )
            report.lookback_matches = list(recent_matches)
        return report, ""

    def _fetch_pongdata_h2h_hrefs(
        self,
        hrefs: Sequence[str],
        player_a: str,
        player_b: str,
        *,
        key: str,
    ) -> Optional[H2HReport]:
        last_detail = "h2h page empty/blocked"
        seen: set[str] = set()
        for href in hrefs:
            path = (href or "").strip()
            if not path or path in seen:
                continue
            seen.add(path)
            url = urljoin(self.pongdata_base + "/", path.lstrip("/"))
            html = self._fetch_httpx(url)
            if not html:
                continue
            report, detail = self._report_from_pongdata_h2h_html(
                html, player_a, player_b, url=url
            )
            if report is not None:
                return report
            last_detail = detail or last_detail
        self._note_failure(key, "pongdata", last_detail)
        return None

    def fetch_pongdata(
        self, player_a: str, player_b: str, *, key: str
    ) -> Optional[H2HReport]:
        """Resolve H2H via pongdata boards, player slugs, then the H2H page.

        Primary path uses ``/today``. When the pair is missing (Chicago evening
        boundary) or lacks an H2H href, falls back to ``/tomorrow`` and then to
        the cached ``/players`` slug directory for a direct
        ``/players/h2h/<slug_a>-vs-<slug_b>`` fetch (both orders).
        """
        boards = self._pongdata_boards()
        if not boards and self._pongdata_today_status == "unavailable":
            # Still allow slug-directory fallback when schedule boards are down.
            logger.info(
                "pongdata boards unavailable (%s / %s); trying player directory",
                self._pongdata_today_status,
                self._pongdata_tomorrow_status,
            )

        fix = find_pongdata_fixture(boards, player_a, player_b) if boards else None
        if fix is not None and fix.meetings < 2 and fix.href:
            # Board already reports a thin sample; confirm via the H2H page.
            report = self._fetch_pongdata_h2h_hrefs(
                [fix.href], player_a, player_b, key=key
            )
            if report is not None:
                return report
            self._note_failure(
                key, "pongdata", f"thin sample ({fix.meetings} meetings)"
            )
            return None

        if fix is not None and fix.href and fix.meetings >= 2:
            return self._fetch_pongdata_h2h_hrefs(
                [fix.href], player_a, player_b, key=key
            )

        # Missing from boards, or present without href → resolve slugs.
        slug_a = self._resolve_pongdata_slug(player_a, boards)
        slug_b = self._resolve_pongdata_slug(player_b, boards)
        if not slug_a or not slug_b:
            missing = [
                name
                for name, slug in ((player_a, slug_a), (player_b, slug_b))
                if not slug
            ]
            if fix is None:
                detail = (
                    "not found on /today"
                    if self._pongdata_tomorrow_status
                    in {"unavailable", "empty", "not_loaded"}
                    else "not found on /today or /tomorrow"
                )
                detail = f"{detail}; unresolved slugs: {', '.join(missing)}"
            else:
                detail = (
                    f"no h2h href; unresolved slugs: {', '.join(missing)}"
                )
            self._note_failure(key, "pongdata", detail)
            return None

        hrefs = build_pongdata_h2h_hrefs(slug_a, slug_b)
        if fix is not None and fix.meetings < 2:
            # Slug path still consulted; page decides thin-sample fail-closed.
            report = self._fetch_pongdata_h2h_hrefs(
                hrefs, player_a, player_b, key=key
            )
            if report is None:
                self._note_failure(
                    key, "pongdata", f"thin sample ({fix.meetings} meetings)"
                )
            return report

        logger.info(
            "pongdata slug fallback for %s vs %s → %s",
            player_a,
            player_b,
            hrefs[0] if hrefs else "?",
        )
        return self._fetch_pongdata_h2h_hrefs(
            hrefs, player_a, player_b, key=key
        )

    def _fetch_pongdata_player_matches(
        self, player_id: str, player_name: str
    ) -> list[PongdataScoreline]:
        if player_id in self._pongdata_player_cache:
            return self._pongdata_player_cache[player_id]
        url = f"{self.pongdata_base}/players/{player_id}/matches"
        html = self._fetch_httpx(url)
        rows = parse_pongdata_player_matches(
            html or "", player_name=player_name, player_id=player_id
        )
        self._pongdata_player_cache[player_id] = rows
        return rows

    def apply_pongdata_session_sweeps(
        self,
        ledger: object,
        candidates: Sequence[object],
        extra_players: Optional[Sequence[str]] = None,
    ) -> int:
        """
        Record today's finished PongData scorelines + same-day W–L into ledger.

        Persists every completed match (not only 0–3 sweeps) so forensic
        backtests and same-day first-match / cold-net vetoes have clean data.
        Uses SportyBet display names from ``candidates`` so vetoes match
        ``selection`` strings exactly.

        Also fetches every player on open tickets (via
        ``ledger.open_ticket_player_names`` / ``extra_players``) so unsettled
        tickets whose fixtures left the upcoming board still get results.

        Returns number of scorelines recorded.
        """
        record = getattr(ledger, "record_leg_scoreline", None)
        record_form = getattr(ledger, "record_same_day_form", None)
        if not callable(record):
            return 0
        fixtures = self._pongdata_boards()
        # Unique SportyBet selections / players appearing in this window.
        sporty_names: list[str] = []
        seen_names: set[str] = set()

        def _add_name(name: object) -> None:
            if not name:
                return
            text = str(name).strip()
            if not text:
                return
            key = text.lower()
            if key in seen_names:
                return
            seen_names.add(key)
            sporty_names.append(text)

        for c in candidates:
            for attr in ("selection", "player_a", "player_b"):
                _add_name(getattr(c, attr, None))
        for name in extra_players or ():
            _add_name(name)
        open_names = getattr(ledger, "open_ticket_player_names", None)
        if callable(open_names):
            try:
                for name in open_names() or []:
                    _add_name(name)
            except Exception as exc:
                logger.info("open-ticket player names skipped: %s", exc)

        recorded = 0
        for sporty in sporty_names:
            pid = self._resolve_pongdata_slug(sporty, fixtures)
            if not pid:
                # Unverifiable — do NOT invent a "has played today" record.
                if callable(record_form):
                    try:
                        record_form(
                            player=sporty,
                            wins=0,
                            losses=0,
                            status="unknown",
                        )
                    except Exception as exc:
                        logger.info(
                            "same-day form unknown mark failed for %s: %s",
                            sporty,
                            exc,
                        )
                continue
            rows = self._fetch_pongdata_player_matches(pid, sporty)
            # Verified empty list = genuine first match of the day (0-0).
            form = same_day_form_from_scorelines(
                rows, sporty, status="verified"
            )
            if callable(record_form):
                try:
                    record_form(
                        player=sporty,
                        wins=form.wins,
                        losses=form.losses,
                        status="verified",
                    )
                except Exception as exc:
                    logger.info(
                        "same-day form record failed for %s: %s", sporty, exc
                    )
            for row in rows:
                if row.score_player > row.score_opponent:
                    winner = sporty
                    score_a, score_b = row.score_player, row.score_opponent
                elif row.score_player < row.score_opponent:
                    winner = row.opponent
                    score_a, score_b = row.score_player, row.score_opponent
                else:
                    continue
                match_id = (
                    f"pongdata:{pid}:{row.match_date.isoformat()}:"
                    f"{slugify_name(row.opponent)}:"
                    f"{int(getattr(row, 'match_order', 0))}:"
                    f"{row.score_player}-{row.score_opponent}"
                )
                try:
                    record(
                        match_id=match_id,
                        player_a=sporty,
                        player_b=row.opponent,
                        winner=winner,
                        score_a=score_a,
                        score_b=score_b,
                        match_order=int(getattr(row, "match_order", 0)),
                    )
                    recorded += 1
                except Exception as exc:
                    logger.info(
                        "pongdata scoreline record failed for %s: %s",
                        sporty,
                        exc,
                    )
        if recorded:
            logger.info("pongdata same-day scorelines recorded: %s", recorded)
        return recorded

    def same_day_form_for(
        self,
        player: str,
        *,
        ledger: Optional[object] = None,
    ) -> SameDayForm:
        """
        Return verified/unknown same-day form for ``player``.

        Prefers a ledger-cached record (from ``apply_pongdata_session_sweeps``);
        otherwise fetches PongData player matches directly.
        """
        if ledger is not None:
            getter = getattr(ledger, "get_same_day_form", None)
            if callable(getter):
                cached = getter(player)
                if cached is not None:
                    return cached
        fixtures = self._pongdata_boards()
        pid = self._resolve_pongdata_slug(player, fixtures)
        if not pid:
            return SameDayForm(player=player, status="unknown")
        rows = self._fetch_pongdata_player_matches(pid, player)
        return same_day_form_from_scorelines(rows, player, status="verified")

    def _fetch_source(
        self,
        *,
        source: str,
        build_urls,
        player_a: str,
        player_b: str,
        key: str,
    ) -> H2HReport:
        tried: list[str] = []
        last_url = ""
        for url in build_urls(player_a, player_b):
            last_url = url
            tried.append(url)
            html = self._fetch(url)
            if html is None:
                continue
            report = parse_h2h_html(html, player_a, player_b, source)
            report.url = url
            report.matches = report.matches[: self.lookback]
            if report.match_count >= 2:
                wins_a = sum(
                    1 for m in report.matches if selection_in_name(player_a, m.winner)
                )
                wins_b = sum(
                    1 for m in report.matches if selection_in_name(player_b, m.winner)
                )
                meetings = wins_a + wins_b or report.match_count
                rate = wins_a / meetings if meetings else 0.0
                report.reason = (
                    f"{source}: {wins_a}-{wins_b} ({rate:.0%} over {meetings} meetings)"
                )
                report.verified = True
                report.auto_pass = False
                return report
            if report.match_count == 1:
                # Keep thin sample but continue trying orientations/sources.
                continue

        self._note_failure(
            key,
            source,
            "empty/blocked" if tried else "no url",
        )
        return H2HReport(
            player_a=player_a,
            player_b=player_b,
            source=source,
            verified=False,
            auto_pass=True,
            reason=f"{source} H2H page empty/unavailable",
            url=last_url,
        )

    def fetch_primary(self, player_a: str, player_b: str) -> H2HReport:
        key = fixture_cache_key(player_a, player_b)

        def build_urls(a: str, b: str) -> list[str]:
            return [
                build_ogtt_url(self.primary_base, a, b),
                build_ogtt_url(self.primary_base, b, a),
            ]

        return self._fetch_source(
            source="ogtabletennis",
            build_urls=build_urls,
            player_a=player_a,
            player_b=player_b,
            key=key,
        )

    def fetch_secondary(self, player_a: str, player_b: str) -> H2HReport:
        key = fixture_cache_key(player_a, player_b)

        def build_urls(a: str, b: str) -> list[str]:
            return [
                build_aiscore_url(self.secondary_base, a, b),
                build_aiscore_url(self.secondary_base, b, a),
            ]

        return self._fetch_source(
            source="aiscore",
            build_urls=build_urls,
            player_a=player_a,
            player_b=player_b,
            key=key,
        )

    def fetch_tertiary(self, player_a: str, player_b: str) -> H2HReport:
        key = fixture_cache_key(player_a, player_b)

        def build_urls(a: str, b: str) -> list[str]:
            return [
                build_scores24_url(self.tertiary_base, a, b),
                build_scores24_url(self.tertiary_base, b, a),
                build_scores24_surname_url(self.tertiary_base, a, b),
                build_scores24_surname_url(self.tertiary_base, b, a),
            ]

        return self._fetch_source(
            source="scores24",
            build_urls=build_urls,
            player_a=player_a,
            player_b=player_b,
            key=key,
        )

    def verify(
        self, player_a: str, player_b: str, selection: Optional[str] = None
    ) -> H2HReport:
        """
        Verify H2H / form. Returns ``auto_pass=True`` (unverifiable) when:
        - 0 or 1 H2H matches found
        - H2H cannot be verified from any source (403/timeout/empty)

        Strategy MUST treat auto_pass / <2 meetings as FAIL CLOSED (reject).
        Each fixture is looked up once and cached (both sides share the report).
        """
        a = (player_a or "").strip()
        b = (player_b or "").strip()
        if not a or not b or a.lower() == b.lower() or "\n" in a or "\n" in b:
            return H2HReport(
                player_a=player_a,
                player_b=player_b,
                source="invalid",
                matches=[],
                verified=False,
                auto_pass=True,
                reason="Auto-PASS: invalid/identical player names (unverifiable)",
            )

        key = fixture_cache_key(player_a, player_b)
        cached = self._cache.get(key)
        if cached is not None:
            # Re-bind selection note without re-fetching.
            report = _copy_h2h_report(
                cached, player_a=player_a, player_b=player_b
            )
            if selection:
                bind_selection_reason(report, selection)
            return report

        self._failures.setdefault(key, [])

        def _bind_selection(report: H2HReport) -> H2HReport:
            if selection:
                return bind_selection_reason(report, selection)
            return report

        # 1) Preferred: pongdata.com plain HTTP (works on Windows + Linux, no CF).
        pong_report = self.fetch_pongdata(player_a, player_b, key=key)
        if pong_report is not None and pong_report.match_count >= 2:
            self._cache[key] = pong_report
            return _bind_selection(pong_report)

        # 2) Backup: ogtt rendered matches board (Playwright; CF-sensitive).
        board_report = self.fetch_ogtt_board(player_a, player_b, key=key)
        if board_report is not None and board_report.match_count >= 2:
            self._cache[key] = board_report
            return _bind_selection(board_report)

        # 3) Direct slug pages (usually CF-blocked; keep as fallback).
        chosen: Optional[H2HReport] = None
        matches: list[H2HMatch] = []

        primary = self.fetch_primary(player_a, player_b)
        if primary.verified and primary.match_count >= 2:
            chosen, matches = primary, list(primary.matches)
        else:
            secondary = self.fetch_secondary(player_a, player_b)
            if secondary.verified and secondary.match_count >= 2:
                chosen, matches = secondary, list(secondary.matches)
            else:
                tertiary = self.fetch_tertiary(player_a, player_b)
                if tertiary.verified and tertiary.match_count >= 2:
                    chosen, matches = tertiary, list(tertiary.matches)
                elif pong_report is not None and pong_report.matches:
                    chosen, matches = pong_report, list(pong_report.matches)
                elif board_report is not None and board_report.matches:
                    chosen, matches = board_report, list(board_report.matches)
                elif primary.matches:
                    chosen, matches = primary, list(primary.matches)
                elif secondary.matches:
                    chosen, matches = secondary, list(secondary.matches)
                else:
                    chosen, matches = tertiary, list(tertiary.matches)

        assert chosen is not None
        if not chosen.verified or len(matches) <= 1:
            fail_bits = self._failures.get(key) or []
            # Dedupe failure notes
            seen_f: set[str] = set()
            uniq_f: list[str] = []
            for f in fail_bits:
                if f not in seen_f:
                    seen_f.add(f)
                    uniq_f.append(f)
            detail = ", ".join(uniq_f) if uniq_f else "all sources empty/blocked"
            report = H2HReport(
                player_a=player_a,
                player_b=player_b,
                source=chosen.source,
                matches=matches,
                verified=False,
                auto_pass=True,
                reason=(
                    f"Auto-PASS: unverifiable ({detail})"
                    if len(matches) <= 1
                    else f"Auto-PASS: H2H unverifiable ({detail})"
                ),
                url=chosen.url,
            )
            self._cache[key] = report
            return report

        # Preserve all-time / recent aggregates from the chosen source when present.
        last_days = chosen.last_h2h_days_ago
        if last_days is None:
            last_days = compute_last_h2h_days_ago(matches)
        report = H2HReport(
            player_a=player_a,
            player_b=player_b,
            source=chosen.source,
            matches=matches,
            verified=True,
            auto_pass=False,
            reason=chosen.reason or "H2H verified",
            url=chosen.url,
            meetings=chosen.meetings or len(matches),
            wins_a=chosen.wins_a,
            wins_b=chosen.wins_b,
            recent_meetings=chosen.recent_meetings,
            recent_wins_a=chosen.recent_wins_a,
            recent_wins_b=chosen.recent_wins_b,
            recent_window=chosen.recent_window or self.recent_window,
            uses_recent=chosen.uses_recent,
            last_h2h_days_ago=last_days,
            lookback_matches=list(chosen.lookback_matches or matches),
        )
        if report.wins_a == 0 and report.wins_b == 0 and matches:
            report.wins_a = sum(
                1 for m in matches if selection_in_name(player_a, m.winner)
            )
            report.wins_b = sum(
                1 for m in matches if selection_in_name(player_b, m.winner)
            )
            report.meetings = report.wins_a + report.wins_b or len(matches)
        if selection:
            bind_selection_reason(report, selection)
        self._cache[key] = report
        return report
