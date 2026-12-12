"""H2H and same-day form verification from ogtabletennis + aiscore (+ scores24)."""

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


def slugify_name(name: str) -> str:
    """Lowercase ASCII slug: 'Fan Zhendong' -> 'fan-zhendong'."""
    name = normalize_player_name(name)
    normalized = unicodedata.normalize("NFKD", name)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    ascii_only = ascii_only.lower().strip()
    ascii_only = re.sub(r"[^a-z0-9\s\-]", "", ascii_only)
    ascii_only = re.sub(r"[\s_]+", "-", ascii_only)
    ascii_only = re.sub(r"-+", "-", ascii_only).strip("-")
    return ascii_only


def surname_first_slug(full_name: str) -> str:
    """
    Convert 'Given Surname' / 'Surname Given' style names to surname-first slug.

    SportyBet / Western listings are often 'Given Family'. ogtabletennis uses
    surname-first URLs like 'ma-long-vs-fan-zhendong'. Heuristic: last token is
    surname when there are 2+ tokens; keep as-is for single-token names.
    """
    full_name = normalize_player_name(full_name)
    parts = [p for p in re.split(r"\s+", full_name.strip()) if p]
    if len(parts) >= 2:
        reordered = " ".join([parts[-1], *parts[:-1]])
        return slugify_name(reordered)
    return slugify_name(full_name)


def build_ogtt_url(base: str, player_a: str, player_b: str) -> str:
    a = surname_first_slug(player_a)
    b = surname_first_slug(player_b)
    return f"{base.rstrip('/')}/{a}-vs-{b}"


def build_aiscore_url(base: str, player_a: str, player_b: str) -> str:
    a = slugify_name(player_a)
    b = slugify_name(player_b)
    return f"{base.rstrip('/')}/{a}-vs-{b}"


def build_scores24_url(base: str, player_a: str, player_b: str) -> str:
    """scores24.live style H2H slug (given-family)."""
    a = slugify_name(player_a)
    b = slugify_name(player_b)
    return f"{base.rstrip('/')}/{a}-vs-{b}"


def _parse_score_pairs(text: str) -> list[tuple[str, str, str]]:
    """Extract (left, right, score) triples from free text where possible."""
    results: list[tuple[str, str, str]] = []
    # Pattern like "Player A 3-1 Player B" or "3:1"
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

    # Also look for structured table rows with scores
    for row in soup.select("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        joined = " ".join(cells)
        score_m = re.search(r"(\d)\s*[-:]\s*(\d)", joined)
        if not score_m:
            continue
        sa, sb = int(score_m.group(1)), int(score_m.group(2))
        # Prefer identifying players by name presence
        lower = joined.lower()
        a_in = player_a.lower().split()[-1] in lower
        b_in = player_b.lower().split()[-1] in lower
        if not (a_in and b_in):
            continue
        if sa == sb:
            continue
        if sa > sb:
            # Heuristic: first mentioned surname wins if score left>right
            winner, loser = player_a, player_b
            if lower.find(player_b.lower().split()[-1]) < lower.find(
                player_a.lower().split()[-1]
            ):
                # player_b listed first with higher left score
                winner, loser = player_b, player_a
            matches.append(H2HMatch(winner=winner, loser=loser, score=f"{sa}-{sb}"))
        else:
            winner, loser = player_b, player_a
            matches.append(H2HMatch(winner=winner, loser=loser, score=f"{sb}-{sa}"))

    # Dedupe by (winner, loser, score)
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


# Browser-like fallback headers help when sites soft-block bare bot UAs.
# Cloudflare 403s can still happen; callers must treat None as auto-PASS.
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
        # Optional Playwright page/request context fetcher for Cloudflare 403s.
        self.browser_fetch = browser_fetch

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> "H2HClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def set_browser_fetch(self, fn: Optional[BrowserFetchFn]) -> None:
        """Attach / clear a Playwright-backed fetcher mid-scan."""
        self.browser_fetch = fn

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
            # Cloudflare challenge pages often return 200 with a JS interstitial.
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

    def _fetch_source(
        self,
        *,
        source: str,
        build_url,
        player_a: str,
        player_b: str,
    ) -> H2HReport:
        url = build_url(player_a, player_b)
        html = self._fetch(url)
        if html is None:
            url_swap = build_url(player_b, player_a)
            html = self._fetch(url_swap)
            url = url_swap if html is not None else url
        if html is None:
            return H2HReport(
                player_a=player_a,
                player_b=player_b,
                source=source,
                verified=False,
                auto_pass=True,
                reason=f"{source} H2H page empty/unavailable",
                url=url,
            )
        report = parse_h2h_html(html, player_a, player_b, source)
        report.url = url
        report.matches = report.matches[: self.lookback]
        return report

    def fetch_primary(self, player_a: str, player_b: str) -> H2HReport:
        return self._fetch_source(
            source="ogtabletennis",
            build_url=lambda a, b: build_ogtt_url(self.primary_base, a, b),
            player_a=player_a,
            player_b=player_b,
        )

    def fetch_secondary(self, player_a: str, player_b: str) -> H2HReport:
        return self._fetch_source(
            source="aiscore",
            build_url=lambda a, b: build_aiscore_url(self.secondary_base, a, b),
            player_a=player_a,
            player_b=player_b,
        )

    def fetch_tertiary(self, player_a: str, player_b: str) -> H2HReport:
        return self._fetch_source(
            source="scores24",
            build_url=lambda a, b: build_scores24_url(self.tertiary_base, a, b),
            player_a=player_a,
            player_b=player_b,
        )

    def verify(
        self, player_a: str, player_b: str, selection: Optional[str] = None
    ) -> H2HReport:
        """
        Verify H2H / form. Returns ``auto_pass=True`` (unverifiable) when:
        - 0 or 1 H2H matches found
        - H2H cannot be verified from any source (403/timeout/empty)

        Strategy MUST treat auto_pass / <2 meetings as FAIL CLOSED (reject).
        """
        # Refuse obviously broken equal/multiline names early.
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

        primary = self.fetch_primary(player_a, player_b)
        matches = list(primary.matches)
        chosen = primary

        if not primary.verified or primary.match_count == 0:
            secondary = self.fetch_secondary(player_a, player_b)
            if secondary.verified and secondary.matches:
                matches = list(secondary.matches)
                chosen = secondary
            elif not matches:
                tertiary = self.fetch_tertiary(player_a, player_b)
                if tertiary.verified and tertiary.matches:
                    matches = list(tertiary.matches)
                    chosen = tertiary
                elif tertiary.matches and not matches:
                    matches = list(tertiary.matches)
                    chosen = tertiary

        if not chosen.verified or len(matches) <= 1:
            return H2HReport(
                player_a=player_a,
                player_b=player_b,
                source=chosen.source,
                matches=matches,
                verified=False,
                auto_pass=True,
                reason=(
                    "Auto-PASS: 0/1-match H2H or unverifiable matchup"
                    if len(matches) <= 1
                    else "Auto-PASS: H2H unverifiable"
                ),
                url=chosen.url,
            )

        # Soft form signal: if selection is specified, check recent win rate
        report = H2HReport(
            player_a=player_a,
            player_b=player_b,
            source=chosen.source,
            matches=matches,
            verified=True,
            auto_pass=False,
            reason="H2H verified",
            url=chosen.url,
        )

        if selection:
            sel = selection.lower()
            wins = sum(1 for m in matches if sel in m.winner.lower())
            losses = sum(1 for m in matches if sel in m.loser.lower())
            # Do not hard-fail; strategy applies session learning separately.
            report.reason = f"H2H verified ({wins}W-{losses}L in last {len(matches)})"

        return report
