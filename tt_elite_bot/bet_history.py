"""SportyBet Bet History parsing — authoritative ticket settlement source."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# Booking codes are 6 alphanumeric with at least one digit.
_BOOKING_RE = re.compile(r"\b([A-Z0-9]{6})\b")
_STAKE_RE = re.compile(
    r"(?:stake|total\s*stake|bet\s*amount)[:\s]*"
    r"(?:NGN|₦)?\s*([0-9][0-9,]*(?:\.\d+)?)",
    re.I,
)
_PAYOUT_RE = re.compile(
    r"(?:returns?|payout|paid|won)[:\s]*"
    r"(?:NGN|₦)?\s*([0-9][0-9,]*(?:\.\d+)?)",
    re.I,
)
_TIME_RE = re.compile(r"\b(\d{1,2}:\d{2})(?:\s*[AP]M)?\b", re.I)
_NAME_RE = re.compile(
    r"\b([A-Z][A-Za-z'’\-]+,\s*[A-Z][A-Za-z'’\-]+)\b"
)
_SCORE_RE = re.compile(r"\b(\d+)\s*[-–:]\s*(\d+)\b")
_STATUS_RE = re.compile(
    r"\b(Won|Lost|Void|Cash\s*out|Cashout|Open|Pending|Unsettled|Running)\b",
    re.I,
)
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
    }
)


def _valid_booking(code: str) -> bool:
    text = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{6}", text):
        return False
    if text in _INVALID_BOOKING:
        return False
    # SportyBet codes are mixed alnum — reject pure digits (ticket-id tails)
    # and pure letters (chrome words).
    return bool(re.search(r"\d", text) and re.search(r"[A-Z]", text))


def _parse_money(raw: str) -> Optional[float]:
    text = (raw or "").replace(",", "").strip()
    if not text:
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


@dataclass
class HistoryTicketLeg:
    """One leg as shown on a SportyBet Bet History card/detail."""

    selection: str = ""
    player_a: str = ""
    player_b: str = ""
    start_time: Optional[str] = None
    odds: Optional[float] = None
    result: Optional[str] = None  # won | lost | void | open
    score: Optional[str] = None  # e.g. "3-2"


@dataclass
class HistoryTicket:
    """One SportyBet Bet History ticket (settled or open)."""

    booking_code: str = ""
    ticket_id: str = ""
    status: str = ""  # won | lost | void | cashout | open
    stake_ngn: Optional[float] = None
    payout_ngn: Optional[float] = None
    placed_hint: str = ""
    raw_text: str = ""
    legs: list[HistoryTicketLeg] = field(default_factory=list)

    @property
    def is_settled(self) -> bool:
        return self.status in {"won", "lost", "void", "cashout"}


def _clean_name(raw: str) -> str:
    return " ".join((raw or "").split())


def _split_history_cards(text: str) -> list[str]:
    """Split page text into rough ticket cards."""
    body = (text or "").strip()
    if not body:
        return []
    # Prefer explicit card markers when present in HTML fixtures.
    if 'class="bet-item"' in body or "class='bet-item'" in body:
        parts = re.split(
            r'(?=<div[^>]+class=["\'][^"\']*bet-item)',
            body,
            flags=re.I,
        )
        cards = [p.strip() for p in parts if "bet-item" in p.lower()]
        if cards:
            return cards
    # Booking-code anchored split (works on plain text dumps).
    matches = list(_BOOKING_RE.finditer(body.upper()))
    valid_spans: list[tuple[int, str]] = []
    for m in matches:
        code = m.group(1)
        if _valid_booking(code):
            valid_spans.append((m.start(), code))
    if len(valid_spans) >= 2:
        cards = []
        for i, (start, _) in enumerate(valid_spans):
            end = valid_spans[i + 1][0] if i + 1 < len(valid_spans) else len(body)
            # Include a little context before the code for stake/status.
            chunk_start = max(0, start - 120)
            cards.append(body[chunk_start:end].strip())
        return [c for c in cards if c]
    if valid_spans:
        return [body]
    # Last resort: split on Won/Lost/Void lines.
    parts = re.split(r"(?=\b(?:Won|Lost|Void|Cash\s*out)\b)", body, flags=re.I)
    return [p.strip() for p in parts if p.strip() and _STATUS_RE.search(p)]


def _leg_result_near(fragment: str) -> Optional[str]:
    m = _STATUS_RE.search(fragment)
    if not m:
        return None
    return _norm_status(m.group(1))


def _parse_legs_from_card(card: str, *, ticket_status: str) -> list[HistoryTicketLeg]:
    names = [_clean_name(n) for n in _NAME_RE.findall(card)]
    uniq: list[str] = []
    for n in names:
        if n not in uniq:
            uniq.append(n)
    times = _TIME_RE.findall(card)
    legs: list[HistoryTicketLeg] = []

    # Prefer explicit "Selection @ odds Result [score]" lines.
    line_re = re.compile(
        r"([A-Z][A-Za-z'’\-]+,\s*[A-Z][A-Za-z'’\-]+)\s*"
        r"(?:@\s*(\d+\.\d{2}))?\s*"
        r"(Won|Lost|Void|Open|Pending)?\s*"
        r"(\d+\s*[-–:]\s*\d+)?",
        re.I,
    )
    by_sel: dict[str, HistoryTicketLeg] = {}
    for m in line_re.finditer(card):
        sel = _clean_name(m.group(1))
        key = sel.lower()
        odds = float(m.group(2)) if m.group(2) else None
        result = _norm_status(m.group(3) or "") if m.group(3) else None
        score = None
        if m.group(4):
            sm = _SCORE_RE.search(m.group(4))
            if sm:
                score = f"{sm.group(1)}-{sm.group(2)}"
        # Skip bare name hits with no odds/result/score (e.g. "A vs B" headers).
        if odds is None and not result and not score:
            continue
        prev = by_sel.get(key)
        if prev is None:
            by_sel[key] = HistoryTicketLeg(
                selection=sel,
                odds=odds,
                result=result,
                score=score,
                start_time=times[0] if times else None,
            )
        else:
            if odds is not None:
                prev.odds = odds
            if result:
                prev.result = result
            if score:
                prev.score = score
    legs = list(by_sel.values())

    if legs:
        # If per-leg results missing on a settled single, inherit ticket status.
        if len(legs) == 1 and ticket_status in {"won", "lost", "void"}:
            if not legs[0].result:
                legs[0].result = ticket_status
        return legs

    # Fallback: selection-only names (no invented pairs on multi-leg cards).
    n_matches = max(1, len(uniq) // 2) if len(uniq) >= 2 else 1
    if n_matches <= 1 and len(uniq) == 2:
        a, b = uniq[0], uniq[1]
        # Single: both names are the fixture; pick first as selection default.
        legs.append(
            HistoryTicketLeg(
                selection=a,
                player_a=a,
                player_b=b,
                start_time=times[0] if times else None,
                result=ticket_status if ticket_status in {"won", "lost", "void"} else None,
            )
        )
        return legs
    for i, sel in enumerate(uniq):
        legs.append(
            HistoryTicketLeg(
                selection=sel,
                start_time=times[i] if i < len(times) else (times[0] if times else None),
            )
        )
    return legs


def parse_bet_history_tickets(text: str) -> list[HistoryTicket]:
    """
    Parse SportyBet Bet History page HTML/text into ticket records.

    Robust to layout churn: works on card HTML fixtures and plain inner_text.
    Read-only — no interaction implied.
    """
    tickets: list[HistoryTicket] = []
    seen_codes: set[str] = set()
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

        booking = ""
        for m in _BOOKING_RE.finditer(plain.upper()):
            if _valid_booking(m.group(1)):
                booking = m.group(1)
                break
        if booking and booking in seen_codes:
            continue
        if booking:
            seen_codes.add(booking)

        stake = None
        sm = _STAKE_RE.search(plain)
        if sm:
            stake = _parse_money(sm.group(1))
        payout = None
        # Prefer explicit Returns/Payout over a bare "Won" money match.
        for pat in (
            r"(?:returns?|payout)[:\s]*(?:NGN|₦)?\s*([0-9][0-9,]*(?:\.\d+)?)",
            r"(?:potential\s*win)[:\s]*(?:NGN|₦)?\s*([0-9][0-9,]*(?:\.\d+)?)",
        ):
            pm = re.search(pat, plain, flags=re.I)
            if pm:
                payout = _parse_money(pm.group(1))
                break

        ticket_id = ""
        tid_m = re.search(
            r"(?:ticket|bet)\s*(?:id|#|no\.?)\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{5,})",
            plain,
            flags=re.I,
        )
        if tid_m:
            ticket_id = tid_m.group(1).strip()

        placed_hint = ""
        dt_m = re.search(
            r"\b(\d{1,2}[/.-]\d{1,2}(?:[/.-]\d{2,4})?\s+\d{1,2}:\d{2})\b",
            plain,
        )
        if dt_m:
            placed_hint = dt_m.group(1)

        legs = _parse_legs_from_card(plain, ticket_status=status)
        tickets.append(
            HistoryTicket(
                booking_code=booking,
                ticket_id=ticket_id,
                status=status,
                stake_ngn=stake,
                payout_ngn=payout,
                placed_hint=placed_hint,
                raw_text=plain[:800],
                legs=legs,
            )
        )
    return tickets


def history_results_newest_first(
    tickets: list[HistoryTicket], *, limit: int = 20
) -> list[str]:
    """Map parsed tickets to won/lost/void labels for loss-streak sync."""
    out: list[str] = []
    for t in tickets:
        if t.status in {"won", "lost", "void"}:
            out.append(t.status)
        elif t.status == "cashout":
            # Cashout is settled but not a clean win/loss for streak.
            out.append("void")
        if len(out) >= limit:
            break
    return out


def match_history_ticket(
    open_ticket: dict,
    history: list[HistoryTicket],
) -> Optional[HistoryTicket]:
    """
    Match one open ledger ticket to a History card.

    Prefer booking code, then SportyBet ticket id, then stake + placed hint.
    """
    code = str(open_ticket.get("booking_code") or "").strip().upper()
    tid = str(open_ticket.get("ticket_id") or "").strip().upper()
    if code:
        for h in history:
            if (h.booking_code or "").upper() == code:
                return h
    if tid:
        for h in history:
            if (h.ticket_id or "").upper() == tid:
                return h
            # Some paths store booking code as ticket_id.
            if (h.booking_code or "").upper() == tid:
                return h

    try:
        stake = float(open_ticket.get("stake_ngn") or 0)
    except (TypeError, ValueError):
        stake = 0.0
    placed = str(open_ticket.get("placed_at") or "")
    placed_hm = ""
    if "T" in placed:
        try:
            placed_hm = placed.split("T", 1)[1][:5]
        except Exception:
            placed_hm = ""

    fallback: list[HistoryTicket] = []
    for h in history:
        if not h.is_settled:
            continue
        if stake and h.stake_ngn is not None and abs(h.stake_ngn - stake) > 0.51:
            continue
        if placed_hm and h.placed_hint and placed_hm not in h.placed_hint:
            continue
        fallback.append(h)
    if len(fallback) == 1:
        return fallback[0]
    return None
