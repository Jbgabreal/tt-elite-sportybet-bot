"""H2H verification: ogtabletennis listing board + aiscore/scores24 fallbacks.

Live TT Elite Series lookups (Polish SportyBet ``Last, First`` names) are blocked
by Cloudflare on raw httpx and on many direct H2H slug URLs. The reliable path is
Playwright-rendered ``ogtabletennis.com/matches``, which already shows
``wins N/M`` splits per fixture. Fail-closed: unverifiable / <2 meetings →
``auto_pass=True`` (strategy rejects clean legs).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Optional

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

    @property
    def match_count(self) -> int:
        return len(self.matches)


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
) -> H2HReport:
    """
    Build a verified H2HReport from aggregate win counts.

    Synthetic meeting rows use the caller's SportyBet display names so
    selection matching stays stable for ``Last, First`` strings.
    """
    wins_a = max(0, int(wins_a))
    wins_b = max(0, int(wins_b))
    meetings = wins_a + wins_b
    # Keep the full aggregate record (not a truncated lookback sample) so
    # win-rate math matches the board (e.g. 37-21 over 58, not a 15-meeting slice).
    _ = lookback  # reserved for chronological HTML parsers
    hard_cap = 200
    if meetings > hard_cap and meetings > 0:
        # Rare: proportionally downsample huge histories without flipping the leader.
        ratio_a = wins_a / meetings
        keep_a = max(1 if wins_a else 0, round(hard_cap * ratio_a))
        keep_b = hard_cap - keep_a
        wins_a, wins_b = keep_a, keep_b
        meetings = wins_a + wins_b
    matches: list[H2HMatch] = []
    for _ in range(wins_a):
        matches.append(H2HMatch(winner=player_a, loser=player_b, score="3-1"))
    for _ in range(wins_b):
        matches.append(H2HMatch(winner=player_b, loser=player_a, score="3-1"))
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
    )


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


class H2HClient:
    def __init__(
        self,
        *,
        primary_base: str,
        secondary_base: str,
        tertiary_base: str = "https://scores24.live/en/table-tennis/h2h",
        lookback: int = 15,
        timeout: float = 8.0,
        client: Optional[httpx.Client] = None,
        browser_fetch: Optional[BrowserFetchFn] = None,
        rendered_fetch: Optional[RenderedFetchFn] = None,
    ) -> None:
        self.primary_base = primary_base
        self.secondary_base = secondary_base
        self.tertiary_base = tertiary_base
        self.lookback = lookback
        self._owns_client = client is None
        self.client = client or httpx.Client(
            timeout=timeout,
            headers=dict(_DEFAULT_HEADERS),
            follow_redirects=True,
        )
        self.browser_fetch = browser_fetch
        self.rendered_fetch = rendered_fetch
        self._cache: dict[str, H2HReport] = {}
        self._ogtt_board: Optional[list[OgttBoardCard]] = None
        self._ogtt_board_status: str = "not_loaded"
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

    def set_rendered_fetch(self, fn: Optional[RenderedFetchFn]) -> None:
        """Attach / clear a Playwright page.goto rendered-text fetcher."""
        self.rendered_fetch = fn

    def clear_cache(self) -> None:
        self._cache.clear()
        self._ogtt_board = None
        self._ogtt_board_status = "not_loaded"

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
        if self.rendered_fetch is not None:
            try:
                text = self.rendered_fetch(_OGTT_MATCHES_BOARD)
            except Exception as exc:
                logger.info("ogtt rendered board fetch failed: %s", exc)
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
        logger.info("ogtt matches board loaded: %s cards (%s)", len(cards), self._ogtt_board_status)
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
        return card_to_report(card, player_a, player_b, lookback=self.lookback)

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
            report = H2HReport(
                player_a=player_a,
                player_b=player_b,
                source=cached.source,
                matches=list(cached.matches),
                verified=cached.verified,
                auto_pass=cached.auto_pass,
                reason=cached.reason,
                url=cached.url,
            )
            if selection and report.verified and not report.auto_pass:
                wins = sum(
                    1 for m in report.matches if selection_in_name(selection, m.winner)
                )
                losses = sum(
                    1 for m in report.matches if selection_in_name(selection, m.loser)
                )
                meetings = wins + losses or report.match_count
                rate = wins / meetings if meetings else 0.0
                report.reason = (
                    f"{report.source}: {wins}-{losses} "
                    f"({rate:.0%} over {meetings} meetings)"
                )
            return report

        self._failures.setdefault(key, [])

        # 1) Preferred: ogtt rendered matches board (works under Cloudflare).
        board_report = self.fetch_ogtt_board(player_a, player_b, key=key)
        if board_report is not None and board_report.match_count >= 2:
            self._cache[key] = board_report
            if selection:
                wins = sum(
                    1
                    for m in board_report.matches
                    if selection_in_name(selection, m.winner)
                )
                losses = sum(
                    1
                    for m in board_report.matches
                    if selection_in_name(selection, m.loser)
                )
                meetings = wins + losses or board_report.match_count
                rate = wins / meetings if meetings else 0.0
                board_report.reason = (
                    f"{board_report.source}: {wins}-{losses} "
                    f"({rate:.0%} over {meetings} meetings)"
                )
            return board_report

        # 2) Direct slug pages (usually CF-blocked; keep as fallback).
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

        report = H2HReport(
            player_a=player_a,
            player_b=player_b,
            source=chosen.source,
            matches=matches,
            verified=True,
            auto_pass=False,
            reason=chosen.reason or "H2H verified",
            url=chosen.url,
        )
        if selection:
            wins = sum(
                1 for m in matches if selection_in_name(selection, m.winner)
            )
            losses = sum(
                1 for m in matches if selection_in_name(selection, m.loser)
            )
            meetings = wins + losses or len(matches)
            rate = wins / meetings if meetings else 0.0
            report.reason = (
                f"{report.source}: {wins}-{losses} "
                f"({rate:.0%} over {meetings} meetings)"
            )
        self._cache[key] = report
        return report
