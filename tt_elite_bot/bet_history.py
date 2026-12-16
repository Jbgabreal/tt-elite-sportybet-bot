"""SportyBet Bet History parsing — authoritative ticket settlement source."""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

_STAKE_RE = re.compile(
    r"(?:total\s*stake|stake|bet\s*amount)[:\s]*"
    r"(?:NGN|₦)?\s*([0-9][0-9,]*(?:\.\d+)?)",
    re.I,
)
_ODDS_TOTAL_RE = re.compile(
    r"(?:total\s*odds)[:\s]*([0-9]+(?:\.\d+)?)",
    re.I,
)
_RETURN_RE = re.compile(
    r"(?:total\s*return|returns?|payout)[:\s]*"
    r"(?:NGN|₦)?\s*([0-9][0-9,]*(?:\.\d+)?|--)",
    re.I,
)
_TICKET_ID_RE = re.compile(
    r"(?:ticket\s*details\s*)?\(?\s*(?:ticket\s*)?id\s*[:#]?\s*(\d{4,})\s*\)?",
    re.I,
)
_GAME_ID_RE = re.compile(r"game\s*id\s*[:#]?\s*(\d{3,})", re.I)
_PICK_RE = re.compile(
    r"pick\s*(home|away|[A-Z][A-Za-z'’\-]+(?:,\s*[A-Z][A-Za-z'’\-]+)?)"
    r"\s*@\s*(\d+\.\d{2})",
    re.I,
)
_SCORE_RE = re.compile(r"\b(\d+)\s*[-–:]\s*(\d+)\b")
_STATUS_RE = re.compile(
    r"\b(Won|Lost|Void|Cash\s*out|Cashout|Open|Pending|Unsettled|Running)\b",
    re.I,
)
_TIME_RE = re.compile(r"\b(\d{1,2}:\d{2})(?:\s*[AP]M)?\b", re.I)
# SportyBet list/detail names: "Surname, First" OR "Surname First" (no comma).
_PERSON_NAME = (
    r"[A-Z][A-Za-z'’\-]+"
    r"(?:\s*,\s*[A-Z][A-Za-z'’\-]+|\s+[A-Z][A-Za-z'’\-]+)?"
)
_NAME_RE = re.compile(rf"\b({_PERSON_NAME})\b")
_VS_FIXTURE_RE = re.compile(
    rf"({_PERSON_NAME})\s+(?:v|vs\.?|[-–])\s+({_PERSON_NAME})",
    re.I,
)
_PLACED_DT_RE = re.compile(
    r"\b(\d{1,2}[/.-]\d{1,2}(?:[/.-]\d{2,4})?\s+\d{1,2}:\d{2})\b"
)
_BOOKING_RE = re.compile(r"\b([A-Z0-9]{6})\b")
_INVALID_BOOKING = frozenset(
    {
        "LOGOUT",
        "LOGIN",
        "SPORTS",
        "SUBMIT",
        "CANCEL",
        "BUTTON",
        "STATUS",
        "OPENED",
        "CLOSED",
        "SINGLE",
        "MULTIP",
        "RETURN",
        "AMOUNT",
        "SELECT",
        "FILTER",
        "SETTLE",
        "HISTORY",
        "DETAIL",
        "WINNER",
        "MARKET",
        "DELETE",
        "CASHOU",
    }
)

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

# Match tolerances (Bukola).
_STAKE_TOLERANCE = 0.01
_ODDS_TOLERANCE = 0.02
_PLACED_WITHIN = timedelta(minutes=10)
# List scrape: stop paging once rows are older than the oldest open ticket.
MAX_HISTORY_LIST_PAGES = 3


def _valid_booking(code: str) -> bool:
    text = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{6}", text):
        return False
    if text in _INVALID_BOOKING:
        return False
    return bool(re.search(r"\d", text) and re.search(r"[A-Z]", text))


def _parse_money(raw: str) -> Optional[float]:
    text = (raw or "").replace(",", "").strip()
    if not text or text == "--":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _norm_status(label: str) -> Optional[str]:
    t = re.sub(r"\s+", "", (label or "").strip().lower())
    if t in {"won", "w"}:
        return "won"
    if t in {"lost", "l"}:
        return "lost"
    if t in {"void"}:
        return "void"
    if t in {"cashout", "cashedout"}:
        return "cashout"
    if t in {"open", "pending", "unsettled", "running"}:
        return "open"
    return None


def _norm_side(raw: str) -> str:
    t = (raw or "").strip().lower()
    if t in {"home", "1", "h"}:
        return "home"
    if t in {"away", "2", "a"}:
        return "away"
    return t


def _norm_bet_type(raw: str) -> str:
    t = re.sub(r"\s+", "", (raw or "").strip().lower())
    if t in {"multiple", "multi", "acca", "accumulator"}:
        return "multiple"
    if t in {"single", "singles"}:
        return "single"
    return ""


def _clean_name(raw: str) -> str:
    return " ".join((raw or "").split())


def _canonical_player_tokens(name: str) -> tuple[str, ...]:
    translated = (name or "").translate(_POLISH_FOLD)
    normalized = unicodedata.normalize("NFKD", translated)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return tuple(re.findall(r"[a-z]+", ascii_only))


def _canonical_player_key(name: str) -> tuple[str, ...]:
    return tuple(sorted(_canonical_player_tokens(name)))


def _surname_key(name: str) -> str:
    """
    SportyBet-oriented surname token.

    ``Surname, First`` → surname. ``Surname First`` (no comma, common on the
    Bet History list) → first token. Full canonical tokens alone are too
    brittle when the given name is missing or reformatted.
    """
    raw = _clean_name(name)
    if not raw:
        return ""
    if "," in raw:
        left = raw.split(",", 1)[0]
        toks = _canonical_player_tokens(left)
        return toks[0] if toks else ""
    toks = _canonical_player_tokens(raw)
    return toks[0] if toks else ""


def player_name_key_set(names: Sequence[str]) -> frozenset[tuple[str, ...]]:
    """Order-independent set of canonical player identity keys."""
    keys: set[tuple[str, ...]] = set()
    for name in names:
        key = _canonical_player_key(str(name or ""))
        if key:
            keys.add(key)
    return frozenset(keys)


def player_surname_set(names: Sequence[str]) -> frozenset[str]:
    """Order-independent set of surname tokens for list pre-matching."""
    return frozenset(s for n in names if (s := _surname_key(str(n or ""))))


def game_id_from_leg_payload(leg: dict[str, Any]) -> str:
    """Extract SportyBet fixture/game id from a stored ticket leg."""
    gid = leg.get("game_id")
    if gid is not None and str(gid).strip():
        return str(gid).strip()
    mid = str(leg.get("match_id") or "").strip()
    m = re.match(r"^(?:id:)?(\d+)", mid, flags=re.I)
    if m:
        return m.group(1)
    return ""


def pick_side_from_leg_payload(leg: dict[str, Any]) -> str:
    """Home/away pick for a stored ticket leg."""
    explicit = _norm_side(str(leg.get("pick_side") or "").strip())
    if explicit in {"home", "away"}:
        return explicit
    side = leg.get("side_index")
    try:
        if side is not None and str(side).strip() != "":
            return "home" if int(side) == 0 else "away"
    except (TypeError, ValueError):
        pass
    sel = str(leg.get("selection") or "").strip()
    a = str(leg.get("player_a") or "").strip()
    b = str(leg.get("player_b") or "").strip()
    if sel and a and _canonical_player_key(sel) == _canonical_player_key(a):
        return "home"
    if sel and b and _canonical_player_key(sel) == _canonical_player_key(b):
        return "away"
    return ""


def fixture_pick_key(game_id: str, pick_side: str) -> tuple[str, str]:
    return (str(game_id).strip(), _norm_side(pick_side))


@dataclass
class HistoryTicketLeg:
    """One leg as shown on a SportyBet Bet History card/detail."""

    selection: str = ""
    player_a: str = ""
    player_b: str = ""
    start_time: Optional[str] = None
    odds: Optional[float] = None
    result: Optional[str] = None  # won | lost | void | open
    score: Optional[str] = None  # e.g. "0-3"
    game_id: str = ""
    pick_side: str = ""  # home | away
    pick_label: str = ""  # Away / player name as shown


@dataclass
class HistoryTicket:
    """One SportyBet Bet History ticket (settled or open) — usually from detail."""

    booking_code: str = ""
    ticket_id: str = ""  # SportyBet numeric Ticket Details ID
    status: str = ""  # won | lost | void | cashout | open
    stake_ngn: Optional[float] = None
    total_odds: Optional[float] = None
    payout_ngn: Optional[float] = None
    placed_hint: str = ""
    bet_type: str = ""  # single | multiple
    raw_text: str = ""
    legs: list[HistoryTicketLeg] = field(default_factory=list)

    @property
    def is_settled(self) -> bool:
        return self.status in {"won", "lost", "void", "cashout"}

    def fixture_pick_set(self) -> frozenset[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        for leg in self.legs:
            gid = (leg.game_id or "").strip()
            side = _norm_side(leg.pick_side)
            if gid and side in {"home", "away"}:
                keys.add((gid, side))
        return frozenset(keys)

    def player_name_set(self) -> frozenset[tuple[str, ...]]:
        names: list[str] = []
        for leg in self.legs:
            if leg.player_a:
                names.append(leg.player_a)
            if leg.player_b:
                names.append(leg.player_b)
            if leg.selection:
                names.append(leg.selection)
        return player_name_key_set(names)


@dataclass
class HistoryListRow:
    """One Bet History *list* row (Sport Bets tab) before opening detail."""

    placed_hint: str = ""
    bet_type: str = ""  # single | multiple
    status: str = ""  # won | lost | void | open | …
    stake_ngn: Optional[float] = None
    payout_ngn: Optional[float] = None
    fixtures: list[tuple[str, str]] = field(default_factory=list)  # (home, away)
    raw_text: str = ""
    row_index: int = -1

    def player_names(self) -> list[str]:
        names: list[str] = []
        for home, away in self.fixtures:
            if home:
                names.append(home)
            if away:
                names.append(away)
        return names

    def player_name_set(self) -> frozenset[tuple[str, ...]]:
        return player_name_key_set(self.player_names())

    def surname_set(self) -> frozenset[str]:
        return player_surname_set(self.player_names())

    @property
    def is_settled(self) -> bool:
        return self.status in {"won", "lost", "void", "cashout"}


def local_ticket_fixture_pick_set(
    open_ticket: dict[str, Any],
) -> frozenset[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for leg in open_ticket.get("legs") or []:
        if not isinstance(leg, dict):
            continue
        gid = game_id_from_leg_payload(leg)
        side = pick_side_from_leg_payload(leg)
        if gid and side in {"home", "away"}:
            keys.add((gid, side))
    return frozenset(keys)


def local_ticket_player_names(open_ticket: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for leg in open_ticket.get("legs") or []:
        if not isinstance(leg, dict):
            continue
        for key in ("player_a", "player_b", "selection"):
            val = str(leg.get(key) or "").strip()
            if val:
                names.append(val)
    return names


def local_ticket_player_name_set(
    open_ticket: dict[str, Any],
) -> frozenset[tuple[str, ...]]:
    return player_name_key_set(local_ticket_player_names(open_ticket))


def local_ticket_player_surname_set(
    open_ticket: dict[str, Any],
) -> frozenset[str]:
    return player_surname_set(local_ticket_player_names(open_ticket))


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)


def is_placeholder_ticket_id(ticket_id: object) -> bool:
    """True for UUID-shaped local ids (not SportyBet booking codes)."""
    text = str(ticket_id or "").strip()
    return bool(text and _UUID_RE.fullmatch(text))


def extract_sportybet_ticket_id_from_modal(
    text: str,
    *,
    reject_ids: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """
    Extract Ticket Details ID from success-modal text only.

    Rejects bare ``ID: NNNN`` (listing fixture ids) and any id in
    ``reject_ids`` (typically the placed legs' game ids).
    """
    body = text or ""
    rejected = {str(x).strip() for x in (reject_ids or []) if str(x).strip()}
    patterns = (
        r"Ticket\s*Details\s*\(\s*ID\s*:\s*(\d{4,})\s*\)",
        r"Ticket\s*ID\s*[:#]?\s*(\d{4,})",
    )
    for pat in patterns:
        m = re.search(pat, body, flags=re.I)
        if not m:
            continue
        tid = m.group(1).strip()
        if tid in rejected:
            continue
        return tid
    return None


def ticket_display_label(open_ticket: dict[str, Any]) -> str:
    """
    Human label for logs: real booking code when present, else a clear
    placeholder / no-code marker — never pretends a UUID is a booking code.
    """
    code = str(open_ticket.get("booking_code") or "").strip()
    if code and code.lower() not in {"unknown", "none", "null"}:
        return code
    tid = str(open_ticket.get("ticket_id") or "").strip()
    if is_placeholder_ticket_id(tid):
        return f"placeholder:{tid[:8]}"
    if tid:
        return f"no-code:{tid}"
    return "no-code"


def local_ticket_bet_type(open_ticket: dict[str, Any]) -> str:
    raw = str(open_ticket.get("bet_type") or "").strip().lower()
    if raw in {"acca", "accumulator", "multiple", "multi"}:
        return "multiple"
    if raw in {"single", "singles"}:
        return "single"
    legs = open_ticket.get("legs") or []
    return "single" if len(legs) <= 1 else "multiple"


def _looks_like_ticket_detail(chunk: str) -> bool:
    """True when a chunk has a numeric Ticket ID and/or per-leg Game IDs."""
    plain = re.sub(r"<[^>]+>", " ", chunk or "")
    if _GAME_ID_RE.search(plain):
        return True
    if _TICKET_ID_RE.search(plain) and _STAKE_RE.search(plain):
        return True
    return False


def _split_history_cards(text: str) -> list[str]:
    """Split page text into rough ticket cards / detail blocks."""
    body = (text or "").strip()
    if not body:
        return []
    for marker in (
        r'(?=<div[^>]+class=["\'][^"\']*(?:bet-item|ticket-detail|TicketDetail))',
        r'(?=Ticket\s*Details\s*\(ID\s*:)',
    ):
        parts = re.split(marker, body, flags=re.I)
        cards = [p.strip() for p in parts if _looks_like_ticket_detail(p)]
        if len(cards) >= 1:
            return cards
    matches = list(_TICKET_ID_RE.finditer(body))
    # Prefer Ticket Details (ID: NNNN) anchors over bare "id:" noise in titles.
    detail_matches = [
        m
        for m in matches
        if re.search(
            r"ticket\s*details\s*\(\s*id\s*:",
            body[max(0, m.start() - 40) : m.end() + 5],
            flags=re.I,
        )
        or (
            m.start() > 0
            and _looks_like_ticket_detail(body[m.start() : m.start() + 400])
        )
    ]
    use = detail_matches or matches
    if len(use) >= 2:
        cards = []
        for i, m in enumerate(use):
            start = max(0, m.start() - 40)
            end = use[i + 1].start() if i + 1 < len(use) else len(body)
            chunk = body[start:end].strip()
            if _looks_like_ticket_detail(chunk):
                cards.append(chunk)
        if cards:
            return cards
    if use and _looks_like_ticket_detail(body):
        return [body]
    parts = re.split(r"(?=\b(?:Won|Lost|Void|Cash\s*out)\b)", body, flags=re.I)
    return [
        p.strip()
        for p in parts
        if p.strip() and _STATUS_RE.search(p) and _looks_like_ticket_detail(p)
    ]


def _looks_like_list_row(chunk: str) -> bool:
    """True when a chunk has placed time + stake/type — not page chrome."""
    plain = re.sub(r"<[^>]+>", " ", chunk or "")
    plain = re.sub(r"\s+", " ", plain).strip()
    if not plain:
        return False
    if not _STATUS_RE.search(plain):
        return False
    has_placed = bool(_PLACED_DT_RE.search(plain))
    has_stake = bool(_STAKE_RE.search(plain))
    has_type = bool(re.search(r"\b(?:Multiple|Singles?)\b", plain, flags=re.I))
    # Real list rows always show a placed datetime and stake or type banner.
    return has_placed and (has_stake or has_type)


def _split_list_rows(text: str) -> list[str]:
    """Split Bet History list HTML/text into per-row chunks."""
    body = (text or "").strip()
    if not body:
        return []
    # Only split on a marker when that class actually appears — otherwise
    # re.split returns the whole page as one part and _looks_like_list_row
    # accepts it (multiple datetimes / stakes), collapsing every card.
    marker_specs = (
        (
            r'class=["\'][^"\']*\bm-order-list\b',
            r'(?=<div[^>]+class=["\'][^"\']*\bm-order-list\b)',
        ),
        (
            r'class=["\'][^"\']*(?:bet-item|bet-row|BetItem|ticket-card)',
            r'(?=<div[^>]+class=["\'][^"\']*(?:bet-item|bet-row|BetItem|ticket-card))',
        ),
        (
            r'class=["\'][^"\']*(?:bet-item|bet-row)',
            r'(?=<li[^>]+class=["\'][^"\']*(?:bet-item|bet-row))',
        ),
    )
    for present_re, split_re in marker_specs:
        if not re.search(present_re, body, flags=re.I):
            continue
        parts = re.split(split_re, body, flags=re.I)
        rows = [p.strip() for p in parts if _looks_like_list_row(p)]
        if len(rows) >= 1:
            return rows
    # Fallback: split on placed datetime stamps.
    matches = list(_PLACED_DT_RE.finditer(body))
    if len(matches) >= 2:
        rows = []
        for i, m in enumerate(matches):
            start = m.start()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
            chunk = body[start:end].strip()
            if _looks_like_list_row(chunk):
                rows.append(chunk)
        # Never collapse multi-datetime pages into a single row.
        return rows
    if len(matches) == 1:
        chunk = body[matches[0].start() :].strip()
        return [chunk] if _looks_like_list_row(chunk) else []
    return []


def _parse_m_order_list_card(html: str, *, row_index: int = 0) -> Optional[HistoryListRow]:
    """
    Structured parse of one live ``div.m-order-list`` card.

    time ← span.m-order-left; type ← span.m-order-type; status ←
    span.m-order-status[data-cms-key]; legs ← div.m-order-vs; stake ←
    .m-order-total-stake .stake; return ← .m-order-total-return .stake.
    """
    chunk = html or ""
    # Require real class hooks — title text may mention "m-order-list".
    if not re.search(
        r'class=["\'][^"\']*\bm-order-(?:list|header|left|type|status)\b',
        chunk,
        flags=re.I,
    ):
        return None
    placed_hint = ""
    pm = re.search(
        r'class=["\'][^"\']*m-order-left[^"\']*["\'][^>]*>\s*([^<]+)',
        chunk,
        flags=re.I,
    )
    if pm:
        placed_hint = _clean_name(pm.group(1))
        dt = _PLACED_DT_RE.search(placed_hint)
        placed_hint = dt.group(1) if dt else placed_hint

    bet_type = ""
    tm = re.search(
        r'class=["\'][^"\']*m-order-type[^"\']*["\'][^>]*>\s*([^<]+)',
        chunk,
        flags=re.I,
    )
    if tm:
        bet_type = _norm_bet_type(tm.group(1))

    status = None
    sm = re.search(
        r'class=["\'][^"\']*m-order-status[^"\']*["\'][^>]*'
        r'(?:data-cms-key=["\'](\w+)["\'][^>]*)?>\s*([^<]*)',
        chunk,
        flags=re.I,
    )
    if sm:
        status = _norm_status(sm.group(1) or sm.group(2) or "")
    if not status:
        for m in _STATUS_RE.finditer(re.sub(r"<[^>]+>", " ", chunk)):
            status = _norm_status(m.group(1))
            if status:
                break
    if not status:
        return None

    fixtures: list[tuple[str, str]] = []
    for vm in re.finditer(
        r'class=["\'][^"\']*m-order-vs[^"\']*["\'][^>]*>(.*?)</div>',
        chunk,
        flags=re.I | re.S,
    ):
        inner = re.sub(r"<[^>]+>", " ", vm.group(1))
        inner = re.sub(r"\s+", " ", inner).strip()
        pair = _VS_FIXTURE_RE.search(inner)
        if pair:
            fixtures.append(
                (_clean_name(pair.group(1)), _clean_name(pair.group(2)))
            )

    stake = None
    stm = re.search(
        r'class=["\'][^"\']*m-order-total-stake[^"\']*["\'][^>]*>'
        r'.*?'
        r'class=["\'][^"\']*\bstake\b[^"\']*["\'][^>]*>\s*([0-9][0-9,]*(?:\.\d+)?)',
        chunk,
        flags=re.I | re.S,
    )
    if stm:
        stake = _parse_money(stm.group(1))

    payout = None
    rtm = re.search(
        r'class=["\'][^"\']*m-order-total-return[^"\']*["\'][^>]*>'
        r'.*?'
        r'class=["\'][^"\']*\bstake\b[^"\']*["\'][^>]*>\s*([0-9][0-9,]*(?:\.\d+)?|--)',
        chunk,
        flags=re.I | re.S,
    )
    if rtm:
        payout = _parse_money(rtm.group(1))

    plain = re.sub(r"<[^>]+>", " ", chunk)
    plain = re.sub(r"\s+", " ", plain).strip()
    return HistoryListRow(
        placed_hint=placed_hint,
        bet_type=bet_type,
        status=status,
        stake_ngn=stake,
        payout_ngn=payout,
        fixtures=fixtures,
        raw_text=plain[:800],
        row_index=row_index,
    )


def _parse_leg_blocks(plain: str) -> list[HistoryTicketLeg]:
    """Parse per-leg Game ID / Pick / Result blocks from a detail page."""
    parts = re.split(r"(?=Game\s*ID\s*:)", plain, flags=re.I)
    legs: list[HistoryTicketLeg] = []
    for part in parts:
        gid_m = _GAME_ID_RE.search(part)
        if not gid_m:
            continue
        game_id = gid_m.group(1)
        pick_side = ""
        pick_label = ""
        odds = None
        pm = _PICK_RE.search(part)
        if pm:
            pick_label = pm.group(1).strip()
            pick_side = _norm_side(pick_label)
            try:
                odds = float(pm.group(2))
            except ValueError:
                odds = None
        names = [_clean_name(n) for n in _NAME_RE.findall(part)]
        # Prefer "Home v Away" fixture line when present.
        vs = _VS_FIXTURE_RE.search(part)
        if vs:
            player_a = _clean_name(vs.group(1))
            player_b = _clean_name(vs.group(2))
        else:
            player_a = names[0] if names else ""
            player_b = names[1] if len(names) > 1 else ""
        if pick_side not in {"home", "away"} and pick_label:
            if player_a and _canonical_player_key(pick_label) == _canonical_player_key(
                player_a
            ):
                pick_side = "home"
            elif player_b and _canonical_player_key(
                pick_label
            ) == _canonical_player_key(player_b):
                pick_side = "away"
        result = None
        # Prefer per-leg Won/Lost tick over Result Home/Away market label.
        for sm in _STATUS_RE.finditer(part):
            cand = _norm_status(sm.group(1))
            if cand in {"won", "lost", "void"}:
                result = cand
                break
        if result is None:
            rm = re.search(
                r"\bResult\s*(Home|Away|Won|Lost|Void)\b", part, flags=re.I
            )
            if rm:
                token = rm.group(1).lower()
                if token in {"won", "lost", "void"}:
                    result = token
                elif pick_side in {"home", "away"}:
                    result = "won" if _norm_side(token) == pick_side else "lost"
        score = None
        sm = _SCORE_RE.search(part)
        if sm:
            score = f"{sm.group(1)}-{sm.group(2)}"
        times = _TIME_RE.findall(part)
        selection = ""
        if pick_side == "home" and player_a:
            selection = player_a
        elif pick_side == "away" and player_b:
            selection = player_b
        elif pick_label and "," in pick_label:
            selection = _clean_name(pick_label)
        elif player_a:
            selection = player_a
        legs.append(
            HistoryTicketLeg(
                selection=selection,
                player_a=player_a,
                player_b=player_b,
                start_time=times[-1] if times else None,
                odds=odds,
                result=result,
                score=score,
                game_id=game_id,
                pick_side=pick_side if pick_side in {"home", "away"} else "",
                pick_label=pick_label,
            )
        )
    return legs


def parse_bet_history_tickets(text: str) -> list[HistoryTicket]:
    """
    Parse SportyBet Ticket Details HTML or plain text.

    Detail pages show numeric Ticket ID and per-leg Game IDs — not booking
    codes. Read-only — no interaction implied.
    """
    tickets: list[HistoryTicket] = []
    seen_ids: set[str] = set()
    for card in _split_history_cards(text):
        plain = re.sub(r"<[^>]+>", " ", card)
        plain = re.sub(r"\s+", " ", plain).strip()
        if not plain:
            continue
        status = None
        for m in _STATUS_RE.finditer(plain):
            status = _norm_status(m.group(1))
            if status:
                break
        if not status:
            continue

        tid_m = _TICKET_ID_RE.search(plain)
        ticket_id = tid_m.group(1).strip() if tid_m else ""
        if ticket_id and ticket_id in seen_ids:
            continue
        if ticket_id:
            seen_ids.add(ticket_id)

        booking = ""
        for m in _BOOKING_RE.finditer(plain.upper()):
            if _valid_booking(m.group(1)):
                booking = m.group(1)
                break

        stake = None
        sm = _STAKE_RE.search(plain)
        if sm:
            stake = _parse_money(sm.group(1))
        total_odds = None
        om = _ODDS_TOTAL_RE.search(plain)
        if om:
            try:
                total_odds = float(om.group(1))
            except ValueError:
                total_odds = None
        payout = None
        pm = _RETURN_RE.search(plain)
        if pm:
            payout = _parse_money(pm.group(1))

        placed_hint = ""
        dt_m = _PLACED_DT_RE.search(plain)
        if dt_m:
            placed_hint = dt_m.group(1)

        bet_type = ""
        if re.search(r"\bMultiple\b", plain, flags=re.I):
            bet_type = "multiple"
        elif re.search(r"\bSingles?\b", plain, flags=re.I):
            bet_type = "single"

        legs = _parse_leg_blocks(plain)
        tickets.append(
            HistoryTicket(
                booking_code=booking,
                ticket_id=ticket_id,
                status=status,
                stake_ngn=stake,
                total_odds=total_odds,
                payout_ngn=payout,
                placed_hint=placed_hint,
                bet_type=bet_type,
                raw_text=plain[:1000],
                legs=legs,
            )
        )
    return tickets


def parse_bet_history_list_rows(text: str) -> list[HistoryListRow]:
    """
    Parse SportyBet Bet History *list* rows (Sport Bets tab).

    Prefers structured ``div.m-order-list`` cards (live DOM). Falls back to
    text splitting for older fixtures. List rows show placed datetime,
    Multiple/Singles, status, Home v Away fixtures, Total Stake, and Total
    Return — not Game IDs or booking codes.
    """
    body = text or ""
    rows: list[HistoryListRow] = []
    # Prefer structured per-card parse when live HTML class hooks are present.
    if re.search(
        r'class=["\'][^"\']*\bm-order-list\b', body, flags=re.I
    ):
        parts = re.split(
            r'(?=<div[^>]+class=["\'][^"\']*\bm-order-list\b)',
            body,
            flags=re.I,
        )
        for idx, chunk in enumerate(parts):
            parsed = _parse_m_order_list_card(chunk, row_index=len(rows))
            if parsed is not None and (parsed.placed_hint or parsed.stake_ngn):
                rows.append(parsed)
        if rows:
            return rows

    for idx, chunk in enumerate(_split_list_rows(body)):
        # Structured path for individual cards that landed via split.
        structured = _parse_m_order_list_card(chunk, row_index=idx)
        if structured is not None:
            rows.append(structured)
            continue
        plain = re.sub(r"<[^>]+>", " ", chunk)
        plain = re.sub(r"\s+", " ", plain).strip()
        if not plain:
            continue
        status = None
        for m in _STATUS_RE.finditer(plain):
            status = _norm_status(m.group(1))
            if status:
                break
        if not status:
            continue
        placed_hint = ""
        dt_m = _PLACED_DT_RE.search(plain)
        if dt_m:
            placed_hint = dt_m.group(1)
        bet_type = ""
        tm = re.search(r"\b(Multiple|Singles?)\b", plain, flags=re.I)
        if tm:
            bet_type = _norm_bet_type(tm.group(1))
        stake = None
        sm = _STAKE_RE.search(plain)
        if sm:
            stake = _parse_money(sm.group(1))
        payout = None
        pm = _RETURN_RE.search(plain)
        if pm:
            payout = _parse_money(pm.group(1))
        fixtures: list[tuple[str, str]] = []
        for vm in _VS_FIXTURE_RE.finditer(plain):
            fixtures.append((_clean_name(vm.group(1)), _clean_name(vm.group(2))))
        if not fixtures and re.search(r"\s(?:v|vs\.?)\s", plain, flags=re.I):
            _skip = {
                "total",
                "stake",
                "return",
                "multiple",
                "singles",
                "single",
                "won",
                "lost",
                "void",
                "running",
                "ticket",
                "details",
                "market",
                "winner",
                "result",
                "pick",
                "game",
                "bonus",
                "odds",
            }
            loose = [
                _clean_name(n)
                for n in _NAME_RE.findall(plain)
                if _surname_key(n) and _surname_key(n) not in _skip
            ]
            if len(loose) >= 2:
                for i in range(0, len(loose) - 1, 2):
                    fixtures.append((loose[i], loose[i + 1]))
        if stake is None and not fixtures:
            continue
        rows.append(
            HistoryListRow(
                placed_hint=placed_hint,
                bet_type=bet_type,
                status=status,
                stake_ngn=stake,
                payout_ngn=payout,
                fixtures=fixtures,
                raw_text=plain[:800],
                row_index=idx,
            )
        )
    return rows


def history_results_newest_first(
    tickets: list[HistoryTicket], *, limit: int = 20
) -> list[str]:
    """Map parsed tickets to won/lost/void labels for loss-streak sync."""
    out: list[str] = []
    for t in tickets:
        if t.status in {"won", "lost", "void"}:
            out.append(t.status)
        elif t.status == "cashout":
            out.append("void")
        if len(out) >= limit:
            break
    return out


def _parse_placed_hint(
    hint: str, *, settings: Any = None
) -> Optional[datetime]:
    """Parse ``15/12/2026 12:05`` (or ``15/12 12:05``) in site timezone."""
    text = (hint or "").strip()
    if not text:
        return None
    try:
        from tt_elite_bot.notifier import site_tz_from_settings

        tz = site_tz_from_settings(settings)
    except Exception:
        tz = None
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%y %H:%M", "%d-%m-%Y %H:%M"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=tz) if tz else dt
        except ValueError:
            continue
    m = re.match(r"(\d{1,2})[/.-](\d{1,2})\s+(\d{1,2}:\d{2})", text)
    if m:
        try:
            from tt_elite_bot.notifier import site_tz_from_settings

            now = datetime.now(site_tz_from_settings(settings))
            hh, mm = m.group(3).split(":")
            dt = now.replace(
                day=int(m.group(1)),
                month=int(m.group(2)),
                hour=int(hh),
                minute=int(mm),
                second=0,
                microsecond=0,
            )
            return dt
        except Exception:
            return None
    return None


def _placed_at_dt(open_ticket: dict[str, Any], settings: Any = None) -> Optional[datetime]:
    raw = str(open_ticket.get("placed_at") or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _dt_delta_abs(left: datetime, right: datetime) -> Optional[timedelta]:
    try:
        if left.tzinfo and right.tzinfo is None:
            right = right.replace(tzinfo=left.tzinfo)
        elif right.tzinfo and left.tzinfo is None:
            left = left.replace(tzinfo=right.tzinfo)
        elif left.tzinfo and right.tzinfo and left.tzinfo != right.tzinfo:
            right = right.astimezone(left.tzinfo)
        return abs(left - right)
    except Exception:
        return None


def oldest_open_placed_at(
    open_tickets: Sequence[dict[str, Any]], *, settings: Any = None
) -> Optional[datetime]:
    """Earliest ``placed_at`` among open local tickets (for list pagination)."""
    oldest: Optional[datetime] = None
    for ticket in open_tickets:
        dt = _placed_at_dt(ticket, settings=settings)
        if dt is None:
            continue
        if oldest is None or dt < oldest:
            oldest = dt
    return oldest


def list_page_still_relevant(
    rows: Sequence[HistoryListRow],
    *,
    oldest_open: Optional[datetime],
    settings: Any = None,
    buffer: timedelta = _PLACED_WITHIN,
) -> bool:
    """
    True when this list page may still contain tickets at/after ``oldest_open``.

    SportyBet lists newest-first. Stop paging when every row on the page is
    older than ``oldest_open - buffer`` (or when no placed times parse).
    """
    if oldest_open is None:
        return False
    floor = oldest_open - buffer
    any_parsed = False
    for row in rows:
        remote = _parse_placed_hint(row.placed_hint, settings=settings)
        if remote is None:
            continue
        any_parsed = True
        # Compare with tz alignment.
        try:
            if remote.tzinfo is None and oldest_open.tzinfo is not None:
                remote = remote.replace(tzinfo=oldest_open.tzinfo)
            elif (
                remote.tzinfo is not None
                and oldest_open.tzinfo is not None
                and remote.tzinfo != oldest_open.tzinfo
            ):
                remote = remote.astimezone(oldest_open.tzinfo)
        except Exception:
            continue
        if remote >= floor:
            return True
    # No parseable times — do not keep paging blindly.
    return False if any_parsed or not rows else False


def should_fetch_next_list_page(
    *,
    page_number: int,
    rows: Sequence[HistoryListRow],
    oldest_open: Optional[datetime],
    settings: Any = None,
    max_pages: int = MAX_HISTORY_LIST_PAGES,
) -> bool:
    """Pagination stop: cap ``max_pages`` and stop when rows are too old."""
    if page_number >= max_pages:
        return False
    if not rows:
        return False
    return list_page_still_relevant(
        rows, oldest_open=oldest_open, settings=settings
    )


def explain_prematch_list_row(
    row: HistoryListRow,
    open_ticket: dict[str, Any],
    *,
    settings: Any = None,
) -> dict[str, Any]:
    """
    Diagnose list-page pre-match for one open local vs one History row.

    Returns a dict with ``matched`` and per-field reasons (time/type/names/stake)
    suitable for activity logs.
    """
    reasons: list[str] = []
    matched = True
    if not row.is_settled:
        matched = False
        reasons.append(f"status={row.status or '?'} (need settled)")

    local_type = local_ticket_bet_type(open_ticket)
    if local_type and row.bet_type and local_type != row.bet_type:
        matched = False
        reasons.append(f"type local={local_type} row={row.bet_type}")
    elif local_type or row.bet_type:
        reasons.append(f"type ok ({local_type or row.bet_type})")

    try:
        stake = float(open_ticket.get("stake_ngn") or 0)
    except (TypeError, ValueError):
        stake = 0.0
    if stake and row.stake_ngn is not None:
        diff = abs(float(row.stake_ngn) - stake)
        if diff > _STAKE_TOLERANCE:
            matched = False
            reasons.append(
                f"stake local={stake:.2f} row={float(row.stake_ngn):.2f} "
                f"delta={diff:.2f}"
            )
        else:
            reasons.append(f"stake ok ({stake:.2f})")
    elif stake and row.stake_ngn is None:
        matched = False
        reasons.append(f"stake row missing (local={stake:.2f})")

    local_surnames = local_ticket_player_surname_set(open_ticket)
    remote_surnames = row.surname_set()
    if not local_surnames:
        matched = False
        reasons.append("names local empty")
    elif not remote_surnames:
        matched = False
        reasons.append("names row empty (fixture parse miss)")
    elif local_surnames != remote_surnames:
        matched = False
        reasons.append(
            f"names local={sorted(local_surnames)} row={sorted(remote_surnames)}"
        )
    else:
        reasons.append(f"names ok ({sorted(local_surnames)})")

    local_placed = _placed_at_dt(open_ticket, settings=settings)
    remote_placed = _parse_placed_hint(row.placed_hint, settings=settings)
    if local_placed is not None and remote_placed is not None:
        delta = _dt_delta_abs(local_placed, remote_placed)
        if delta is None:
            matched = False
            reasons.append("time compare failed")
        elif delta > _PLACED_WITHIN:
            matched = False
            reasons.append(
                f"time delta={delta.total_seconds():.0f}s "
                f"(limit={_PLACED_WITHIN.total_seconds():.0f}s) "
                f"local={local_placed.isoformat()} "
                f"row={remote_placed.isoformat()}"
            )
        else:
            reasons.append(f"time ok (delta={delta.total_seconds():.0f}s)")
    elif local_placed is None and remote_placed is None:
        reasons.append("time both missing (skipped)")
    elif local_placed is None:
        reasons.append("time local placed_at missing (skipped)")
    else:
        reasons.append("time row placed hint missing (skipped)")

    label = ticket_display_label(open_ticket)
    return {
        "matched": matched,
        "booking_code": open_ticket.get("booking_code"),
        "local_ticket_id": open_ticket.get("ticket_id"),
        "row_placed": row.placed_hint,
        "row_status": row.status,
        "row_stake": row.stake_ngn,
        "reasons": reasons,
        "summary": (
            f"{label}: {'MATCH' if matched else 'no'} — " + "; ".join(reasons)
        ),
    }


def prematch_list_row(
    row: HistoryListRow,
    open_ticket: dict[str, Any],
    *,
    settings: Any = None,
) -> bool:
    """
    Soft list-page pre-match: placed time (±10 min, site tz), bet type,
    surname set, and stake (±0.01). Does not open the detail page.
    """
    return bool(
        explain_prematch_list_row(
            row, open_ticket, settings=settings
        ).get("matched")
    )


def find_open_tickets_for_list_row(
    row: HistoryListRow,
    open_tickets: Sequence[dict[str, Any]],
    *,
    settings: Any = None,
) -> list[dict[str, Any]]:
    """Return open local tickets that soft-match a list row (0, 1, or many)."""
    return [
        t
        for t in open_tickets
        if prematch_list_row(row, t, settings=settings)
    ]


def best_prematch_for_ticket(
    open_ticket: dict[str, Any],
    rows: Sequence[HistoryListRow],
    *,
    settings: Any = None,
) -> Optional[dict[str, Any]]:
    """Best (closest) list-row diagnosis for one open local ticket."""
    scored: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        info = explain_prematch_list_row(
            row, open_ticket, settings=settings
        )
        score = sum(1 for r in info["reasons"] if r.startswith(("type ok", "stake ok", "names ok", "time ok")))
        if info["matched"]:
            score += 10
        scored.append((score, info))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def match_history_ticket(
    open_ticket: dict[str, Any],
    history: Sequence[HistoryTicket],
    *,
    settings: Any = None,
) -> Optional[HistoryTicket]:
    """
    Match one open ledger ticket to a History / Ticket Details entry.

    Primary: exact set of (game_id, pick_side) legs, confirmed by stake
    (±0.01) and total odds (±0.02). Placement time within ~10 minutes
    (site timezone) is the tie-breaker. Persisted ``sportybet_ticket_id``
    wins when unique. Ambiguous or empty matches return None (caller logs
    and leaves the ticket for PongData / retry).
    """
    settled = [h for h in history if h.is_settled]
    if not settled:
        return None

    local_keys = local_ticket_fixture_pick_set(open_ticket)
    leg_game_ids = {gid for gid, _side in local_keys}

    known = str(open_ticket.get("sportybet_ticket_id") or "").strip()
    # Bad captures stored listing fixture ids as sportybet_ticket_id — ignore.
    if known and known in leg_game_ids:
        logger.warning(
            "Ignoring sportybet_ticket_id %s for %s — equals a leg game id",
            known,
            ticket_display_label(open_ticket),
        )
        known = ""
    if known:
        hits = [h for h in settled if (h.ticket_id or "").strip() == known]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            logger.warning(
                "Ambiguous SportyBet ticket id %s for local %s — skip",
                known,
                open_ticket.get("ticket_id"),
            )
            return None

    if not local_keys:
        return None

    try:
        stake = float(open_ticket.get("stake_ngn") or 0)
    except (TypeError, ValueError):
        stake = 0.0
    try:
        odds = float(
            open_ticket.get("booking_odds")
            or open_ticket.get("total_odds")
            or 0
        )
    except (TypeError, ValueError):
        odds = 0.0

    candidates: list[HistoryTicket] = []
    for h in settled:
        remote_keys = h.fixture_pick_set()
        if not remote_keys or remote_keys != local_keys:
            continue
        if stake and h.stake_ngn is not None:
            if abs(float(h.stake_ngn) - stake) > _STAKE_TOLERANCE:
                continue
        if odds and h.total_odds is not None:
            if abs(float(h.total_odds) - odds) > _ODDS_TOLERANCE:
                continue
        candidates.append(h)

    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    local_placed = _placed_at_dt(open_ticket, settings=settings)
    if local_placed is None:
        logger.warning(
            "Ambiguous History match for local %s (%d candidates, no placed_at) — skip",
            open_ticket.get("ticket_id"),
            len(candidates),
        )
        return None

    timed: list[tuple[float, HistoryTicket]] = []
    for h in candidates:
        remote_dt = _parse_placed_hint(h.placed_hint, settings=settings)
        if remote_dt is None:
            continue
        delta = _dt_delta_abs(local_placed, remote_dt)
        if delta is not None and delta <= _PLACED_WITHIN:
            timed.append((delta.total_seconds(), h))

    if len(timed) == 1:
        return timed[0][1]
    if len(timed) > 1:
        timed.sort(key=lambda item: item[0])
        if timed[1][0] - timed[0][0] > 30:
            return timed[0][1]

    logger.warning(
        "Ambiguous History match for local %s (fixtures=%s, candidates=%d) — skip",
        open_ticket.get("ticket_id"),
        sorted(local_keys),
        len(candidates),
    )
    return None
