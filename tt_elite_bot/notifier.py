"""Telegram Bot API notifier for qualifying acca alerts."""

from __future__ import annotations

import html as html_lib
import logging
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from tt_elite_bot.clock import now as clock_now
from tt_elite_bot.config import Settings
from tt_elite_bot.ledger import Ledger
from tt_elite_bot.strategy import AccaTicket, CleanLeg, StrategyResult

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"</?(?:b|strong|i|em|u|s|code|pre|a)(?:\s[^>]*)?>", re.I)
_ANY_TAG_RE = re.compile(r"<[^>]+>")


def escape_html(value: object) -> str:
    """Escape ``&``, ``<``, ``>`` for Telegram HTML parse_mode."""
    return html_lib.escape("" if value is None else str(value), quote=False)


def format_booking_code_line(booking_code: object) -> str:
    """
    Tap-to-copy booking code line for Telegram HTML.

    Example: ``Booking code: <code>GE90DP</code>``
    """
    code = str(booking_code or "").strip() or "unknown"
    return f"Booking code: <code>{escape_html(code)}</code>"


def html_to_plain(text: str) -> str:
    """Strip Telegram HTML tags for a plain-text sendMessage fallback."""
    raw = text or ""
    # Keep code contents; drop only the tags.
    plain = _HTML_TAG_RE.sub("", raw)
    plain = _ANY_TAG_RE.sub("", plain)
    return html_lib.unescape(plain)


def load_zoneinfo(
    key: str,
    *,
    fallback_hours: int,
    fallback_label: str,
) -> tzinfo:
    """
    Resolve an IANA zone, or a fixed UTC offset when tzdata is missing.

    Windows Python often ships without system zoneinfo; ``tzdata`` (pip) fixes
    that, but a missing package must never crash dashboard import.
    """
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError as exc:
        logger.warning(
            "Timezone %s unavailable (%s); using fixed %s. "
            "Install the tzdata package for full IANA zones.",
            key,
            exc,
            fallback_label,
        )
        return timezone(timedelta(hours=fallback_hours))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "Timezone %s failed (%s); using fixed %s",
            key,
            exc,
            fallback_label,
        )
        return timezone(timedelta(hours=fallback_hours))


# Africa/Lagos is UTC+1 year-round (no DST). Toronto falls back to standard EST.
LAGOS_TZ = load_zoneinfo(
    "Africa/Lagos", fallback_hours=1, fallback_label="UTC+1 (WAT)"
)
TORONTO_TZ = load_zoneinfo(
    "America/Toronto", fallback_hours=-5, fallback_label="UTC-5 (EST)"
)
# SportyBet renders HH:MM in the headed browser's local zone — not Lagos.
DEFAULT_SITE_TIMEZONE_NAME = "America/Toronto"
# Half-day window used to roll HH:MM across midnight when only a clock is known.
_KICKOFF_ROLLOVER_HOURS = 12.0
CLEAN_LEG_ODDS_RESEND_DELTA = 0.05
# Default kickoff buffer for clean-leg Telegram alerts (overridden by settings).
CLEAN_LEG_ALERT_START_BUFFER_MINUTES = 2.0
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

# Process default from Settings.site_timezone / SITE_TIMEZONE (empty → detect).
_configured_site_timezone_name: str = ""


def configure_site_timezone(name: Optional[str]) -> None:
    """Remember the preferred IANA site zone from Settings / env."""
    global _configured_site_timezone_name
    _configured_site_timezone_name = (name or "").strip()


def detect_local_timezone_name() -> str:
    """
    Best-effort IANA name for the machine's local zone.

    Prefers ``ZoneInfo.key`` when available; otherwise falls back to
    ``America/Toronto`` (Bukola's Windows host). ``tzlocal`` is optional.
    """
    try:
        import tzlocal  # type: ignore

        name = str(tzlocal.get_localzone_name() or "").strip()
        if name:
            return name
    except Exception:
        pass
    try:
        local = datetime.now().astimezone().tzinfo
        key = getattr(local, "key", None)
        if isinstance(key, str) and key.strip():
            return key.strip()
    except Exception:
        pass
    return DEFAULT_SITE_TIMEZONE_NAME


def resolve_site_timezone(name: Optional[str] = None) -> tzinfo:
    """Resolve Settings/env/auto-detect site zone to a ``tzinfo``."""
    key = (name or "").strip() or _configured_site_timezone_name.strip()
    if not key:
        key = detect_local_timezone_name()
    # America/Toronto fallback hours cover EST; EDT still works when tzdata present.
    fallback_hours = -5 if "Toronto" in key or "New_York" in key else 0
    fallback_label = f"UTC{fallback_hours:+d} ({key})"
    if key == "Africa/Lagos":
        return LAGOS_TZ
    if key == "America/Toronto":
        return TORONTO_TZ
    return load_zoneinfo(key, fallback_hours=fallback_hours, fallback_label=fallback_label)


def site_tz_from_settings(settings: Optional[Settings] = None) -> tzinfo:
    """Site zone from a Settings object, else the process/configured default."""
    name = ""
    if settings is not None:
        name = str(getattr(settings, "site_timezone", "") or "").strip()
    return resolve_site_timezone(name)


def site_session_date(
    settings: Optional[Settings] = None,
    *,
    when: Optional[datetime] = None,
) -> str:
    """
    Calendar day (YYYY-MM-DD) in the site timezone (default America/Toronto).

    Used for daily bet caps, profit targets, and once-per-day alerts so the
    bot day resets at local midnight on Bukola's machine, not UTC.
    """
    tz = site_tz_from_settings(settings)
    now = when or clock_now().astimezone(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(tz).date().isoformat()


def parse_stored_timestamp(value: object) -> Optional[datetime]:
    """
    Parse a stored timestamp (UTC ISO from SQLite, or datetime) to aware UTC.

    Naive values are treated as UTC. Returns None when unparseable.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_site_datetime(
    value: object,
    *,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
) -> Optional[datetime]:
    """Convert a stored UTC timestamp to the site timezone (DST-aware)."""
    utc = parse_stored_timestamp(value)
    if utc is None:
        return None
    site = tz or site_tz_from_settings(settings)
    return utc.astimezone(site)


def site_timezone_abbr(
    *,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
    at: Optional[datetime] = None,
) -> str:
    """Short zone label such as EST / EDT for the site timezone at ``at``."""
    site = tz or site_tz_from_settings(settings)
    moment = at
    if moment is None:
        moment = clock_now().astimezone(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(site)
    abbr = (local.tzname() or local.strftime("%Z") or "").strip()
    if abbr:
        return abbr
    # Fixed-offset fallback (no tzdata): derive UTC±N style label.
    off = local.utcoffset()
    if off is None:
        return ""
    hours = int(off.total_seconds() // 3600)
    return f"UTC{hours:+d}"


def format_site_timestamp(
    value: object,
    *,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
    with_date: bool = False,
    with_seconds: bool = True,
    with_zone: bool = True,
) -> str:
    """
    Human-facing clock in SITE_TIMEZONE.

    Examples: ``05:53:30 EST``, ``2026-12-15 05:53:30 EST``.
    Empty string when ``value`` cannot be parsed.
    """
    local = to_site_datetime(value, settings=settings, tz=tz)
    if local is None:
        return ""
    if with_date:
        body = local.strftime("%Y-%m-%d %H:%M:%S" if with_seconds else "%Y-%m-%d %H:%M")
    else:
        body = local.strftime("%H:%M:%S" if with_seconds else "%H:%M")
    if not with_zone:
        return body
    abbr = site_timezone_abbr(settings=settings, tz=tz, at=local)
    return f"{body} {abbr}".strip()


def format_site_iso(
    value: object,
    *,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
) -> Optional[str]:
    """
    ISO-8601 timestamp in the site timezone with UTC offset.

    Keeps API clients able to parse absolute time while displaying local clock
    via ``HH:MM:SS`` slicing. Returns None when unparseable.
    """
    local = to_site_datetime(value, settings=settings, tz=tz)
    if local is None:
        return None
    return local.isoformat()


def _resolve_kickoff_tz(
    tz: Optional[tzinfo],
    now: Optional[datetime],
    settings: Optional[Settings] = None,
) -> tzinfo:
    if tz is not None:
        return tz
    # Tests often pin ``now`` in the intended zone — honor that when no tz given.
    if now is not None and now.tzinfo is not None:
        return now.tzinfo
    return site_tz_from_settings(settings)


def clean_leg_alert_key(leg: CleanLeg) -> str:
    """Stable session key: prefer game_id, else match_id, plus selection."""
    game_id = (leg.match.game_id or "").strip()
    match_id = (leg.match_id or "").strip()
    selection = (leg.selection or "").strip().lower()
    base = f"id:{game_id}" if game_id else (match_id or selection)
    return f"{base}|{selection}"


def _parse_hhmm(value: Optional[str]) -> Optional[tuple[int, int]]:
    text = (value or "").strip()
    if not text:
        return None
    m = _HHMM_RE.match(text[:5] if len(text) >= 5 and text[2] == ":" else text)
    if not m:
        # Also accept bare HH:MM elsewhere in the string.
        m2 = re.search(r"(\d{1,2}):(\d{2})", text)
        if not m2:
            return None
        hour, minute = int(m2.group(1)), int(m2.group(2))
    else:
        hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def kickoff_in_site_tz(
    start_time: Optional[str],
    *,
    tz: Optional[tzinfo] = None,
    now: Optional[datetime] = None,
    on_date: Optional[date] = None,
    settings: Optional[Settings] = None,
) -> Optional[datetime]:
    """
    Interpret SportyBet HH:MM or a full ISO datetime as a kickoff.

    SportyBet shows start times in the headed browser's local zone (e.g.
    America/Toronto on Bukola's PC), not Africa/Lagos.

    Full ISO / offset timestamps are returned as-is (aware). Clock-only
    ``HH:MM`` uses ``on_date`` when provided; otherwise rolls across midnight:
    if the candidate is more than ~12h in the past relative to ``now``, treat
    it as tomorrow; if more than ~12h in the future, treat it as yesterday.
    """
    text = (start_time or "").strip()
    if not text:
        return None
    # Absolute datetimes first — never scrape HH:MM out of an ISO string.
    if not _HHMM_RE.match(text):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                site = _resolve_kickoff_tz(tz, now, settings)
                dt = dt.replace(tzinfo=site)
            return dt
        except ValueError:
            pass
    parsed = _parse_hhmm(text)
    if parsed is None:
        return None
    hour, minute = parsed
    site = _resolve_kickoff_tz(tz, now, settings)
    current = now.astimezone(site) if now is not None else clock_now().astimezone(site)
    day = on_date or current.date()
    kickoff = datetime(day.year, day.month, day.day, hour, minute, tzinfo=site)
    if on_date is not None:
        return kickoff
    delta_h = (kickoff - current).total_seconds() / 3600.0
    if delta_h < -_KICKOFF_ROLLOVER_HOURS:
        kickoff = kickoff + timedelta(days=1)
    elif delta_h > _KICKOFF_ROLLOVER_HOURS:
        kickoff = kickoff - timedelta(days=1)
    return kickoff


def kickoff_in_lagos(
    start_time: Optional[str],
    *,
    on_date: Optional[date] = None,
    now: Optional[datetime] = None,
    tz: Optional[tzinfo] = None,
    settings: Optional[Settings] = None,
) -> Optional[datetime]:
    """Backward-compatible alias for :func:`kickoff_in_site_tz`."""
    return kickoff_in_site_tz(
        start_time, tz=tz, now=now, on_date=on_date, settings=settings
    )


def match_has_started(
    start_time: Optional[str],
    *,
    now: Optional[datetime] = None,
    tz: Optional[tzinfo] = None,
    settings: Optional[Settings] = None,
) -> bool:
    """True when kickoff is known and ``now`` is at/after kickoff (site tz)."""
    site = _resolve_kickoff_tz(tz, now, settings)
    kickoff = kickoff_in_site_tz(
        start_time, tz=site, now=now, settings=settings
    )
    if kickoff is None:
        return False
    current = now.astimezone(site) if now is not None else clock_now().astimezone(site)
    return current >= kickoff


def minutes_until_kickoff(
    start_time: Optional[str],
    *,
    now: Optional[datetime] = None,
    tz: Optional[tzinfo] = None,
    settings: Optional[Settings] = None,
) -> Optional[float]:
    """Minutes from ``now`` until site-tz kickoff; None when kickoff unknown."""
    site = _resolve_kickoff_tz(tz, now, settings)
    kickoff = kickoff_in_site_tz(
        start_time, tz=site, now=now, settings=settings
    )
    if kickoff is None:
        return None
    current = now.astimezone(site) if now is not None else clock_now().astimezone(site)
    return (kickoff - current).total_seconds() / 60.0


def match_too_close_to_start(
    start_time: Optional[str],
    *,
    min_minutes: float = 5.0,
    now: Optional[datetime] = None,
    tz: Optional[tzinfo] = None,
    settings: Optional[Settings] = None,
) -> bool:
    """
    True when kickoff is known and is within ``min_minutes`` of now (or past).

    Unknown kickoffs are treated as far enough away (do not block).
    """
    if min_minutes is None or float(min_minutes) <= 0:
        return match_has_started(
            start_time, now=now, tz=tz, settings=settings
        )
    remaining = minutes_until_kickoff(
        start_time, now=now, tz=tz, settings=settings
    )
    if remaining is None:
        return False
    return remaining <= float(min_minutes)


def format_kickoff_line(
    start_time: Optional[str],
    *,
    tz: Optional[tzinfo] = None,
    now: Optional[datetime] = None,
    settings: Optional[Settings] = None,
) -> str:
    """Phone-friendly kickoff: site/browser time, optional Lagos secondary."""
    site = _resolve_kickoff_tz(tz, now, settings)
    kickoff = kickoff_in_site_tz(
        start_time, tz=site, now=now, settings=settings
    )
    if kickoff is None:
        raw = (start_time or "").strip()
        return f"Start: {raw}" if raw else "Start: unknown"
    site_label = kickoff.strftime("%H:%M %Z").strip() or kickoff.strftime("%H:%M")
    # Secondary Lagos conversion when the site zone is not already WAT.
    try:
        site_key = getattr(site, "key", "") or ""
    except Exception:
        site_key = ""
    if site_key == "Africa/Lagos":
        return f"Start: {site_label}"
    lagos = kickoff.astimezone(LAGOS_TZ).strftime("%H:%M WAT")
    if lagos[:5] == site_label[:5] and "WAT" in site_label:
        return f"Start: {site_label}"
    return f"Start: {site_label} ({lagos})"


def format_h2h_summary(leg: CleanLeg) -> str:
    meetings = int(leg.h2h_meetings or 0)
    if leg.h2h_win_rate is not None:
        return f"H2H: {leg.h2h_win_rate:.0%} · {meetings} meetings"
    if meetings:
        return f"H2H: {meetings} meetings"
    return "H2H: n/a"


def format_same_day_net(leg: CleanLeg) -> str:
    if leg.same_day_net is None:
        return "Same-day net: n/a"
    wins = leg.same_day_wins
    losses = leg.same_day_losses
    if wins is not None and losses is not None:
        return f"Same-day net: {leg.same_day_net:+d} ({wins}W-{losses}L)"
    return f"Same-day net: {leg.same_day_net:+d}"


def format_clean_leg_block(
    leg: CleanLeg,
    *,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
    now: Optional[datetime] = None,
) -> str:
    tname = (getattr(leg.match, "tournament_name", "") or "").strip()
    lines = [
        f"• {escape_html(leg.match.player_a)} v {escape_html(leg.match.player_b)}",
        f"  {escape_html(leg.selection)} @ {leg.odds:.2f}",
    ]
    if tname:
        lines.append(f"  {escape_html(tname)}")
    lines.extend(
        [
            f"  {escape_html(format_kickoff_line(leg.match.start_time, settings=settings, tz=tz, now=now))}",
            f"  {escape_html(format_h2h_summary(leg))}",
            f"  {escape_html(format_same_day_net(leg))}",
        ]
    )
    if leg.fade_cold_opp:
        lines.append("  FADE COLD OPP")
    return "\n".join(lines)


def format_scan_ticket_note(
    *,
    status: str,
    reason: str = "",
    booking_codes: Optional[Sequence[str]] = None,
    tickets: Optional[int] = None,
) -> str:
    """One-line note: ticket formed/placed this scan, or PASS and why."""
    codes = [str(c).strip() for c in (booking_codes or []) if str(c).strip()]
    status_u = (status or "").strip().upper() or "PASS"
    why = escape_html((reason or "").strip())
    if codes:
        joined = ", ".join(f"<code>{escape_html(c)}</code>" for c in codes)
        return f"Ticket this scan: booked/placed — {joined}"
    if status_u == "QUALIFY" and tickets:
        base = f"Ticket this scan: formed ({tickets} single/acca"
        base += " tickets)" if tickets != 1 else " ticket)"
        return f"{base}" + (f" — {why}" if why else "")
    if status_u == "QUALIFY":
        return f"Ticket this scan: QUALIFY" + (f" — {why}" if why else "")
    if status_u == "PASS":
        return f"PASS" + (f" — {why}" if why else "")
    return f"{escape_html(status_u)}" + (f" — {why}" if why else "")


def _format_ngn(amount: float) -> str:
    return f"₦{float(amount):,.2f}"


def _format_odds(value: float) -> str:
    return f"{float(value):.2f}"


def format_played_odds_line(*, played: float, scanned: float) -> str:
    """Show played odds; annotate scanned when they differ."""
    played_f = float(played)
    scanned_f = float(scanned)
    if abs(played_f - scanned_f) >= 0.005:
        return (
            f"played @{_format_odds(played_f)} "
            f"(scanned {_format_odds(scanned_f)})"
        )
    return f"played @{_format_odds(played_f)}"


def format_booking_alert_message(
    *,
    booking_code: str,
    stake_ngn: float,
    ticket: AccaTicket,
    mode: str,
    dry_run: bool,
    kind: Optional[str] = None,
    played_legs: Optional[Sequence[Mapping[str, Any]]] = None,
    played_total_odds: Optional[float] = None,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
    now: Optional[datetime] = None,
    include_stake: bool = True,
) -> str:
    """
    Placed / booked ticket message for Telegram.

    Main chat (``include_stake=True``): stake + potential return + odds/legs.
    Forward/group chats (``include_stake=False``): no ₦ stake/return amounts.
    """
    is_test = (kind or mode or "").strip().lower() == "test_single"
    bet_type = getattr(ticket, "bet_type", None) or (
        "single" if len(ticket.legs) == 1 else "acca"
    )
    scan_total = float(ticket.total_odds)
    try:
        played_total = (
            float(played_total_odds)
            if played_total_odds is not None
            else scan_total
        )
    except (TypeError, ValueError):
        played_total = scan_total
    if played_total <= 0:
        played_total = scan_total
    stake = float(stake_ngn)
    potential = stake * played_total

    header = "TEST SINGLE" if is_test else ("SINGLE" if bet_type == "single" else "ACCA")
    lines: list[str] = [
        f"<b>{escape_html(header)}</b>",
        "",
        format_booking_code_line(booking_code),
    ]
    if include_stake:
        lines.append(f"<b>STAKE: {escape_html(_format_ngn(stake))}</b>")
        lines.append(
            f"<b>POTENTIAL RETURN: {escape_html(_format_ngn(potential))}</b>"
        )
    lines.append(f"Bet type: <code>{escape_html(bet_type)}</code>")
    if bet_type == "acca" or len(ticket.legs) > 1:
        if abs(played_total - scan_total) >= 0.005:
            lines.append(
                f"Combined odds: <b>{escape_html(_format_odds(played_total))}</b> "
                f"(scanned {escape_html(_format_odds(scan_total))})"
            )
        else:
            lines.append(
                f"Combined odds: <b>{escape_html(_format_odds(played_total))}</b>"
            )
    else:
        # Singles still show the played price at ticket level for clarity.
        if abs(played_total - scan_total) >= 0.005:
            lines.append(
                f"Odds: <b>{escape_html(_format_odds(played_total))}</b> "
                f"(scanned {escape_html(_format_odds(scan_total))})"
            )
        else:
            lines.append(
                f"Odds: <b>{escape_html(_format_odds(played_total))}</b>"
            )

    if is_test:
        lines.append(
            "Mode: <code>test_single</code> (manual live proof — real money)"
        )
    else:
        mode_line = f"Mode: <code>{escape_html(mode)}</code>"
        if dry_run:
            mode_line += " (DRY-RUN — zero money placed)"
        lines.append(mode_line)
    if ticket.label:
        lines.append(f"Ticket: {escape_html(ticket.label)}")

    tid, tname = ticket.ensure_tournament_tag()
    if tname and tid != "mixed":
        lines.append(f"Tournament: <b>{escape_html(tname)}</b>")
    elif tid == "mixed":
        lines.append("Tournament: <b>Mixed</b>")

    time_line = format_site_timestamp(
        now or clock_now().astimezone(timezone.utc),
        settings=settings,
        tz=tz,
        with_date=True,
    )
    lines.extend(
        [
            f"Time: {escape_html(time_line)}",
            "",
            "<b>Legs</b>:",
        ]
    )

    played_by_index = list(played_legs or [])
    for i, leg in enumerate(ticket.legs):
        scanned = float(leg.odds)
        played = scanned
        booked = played_by_index[i] if i < len(played_by_index) else {}
        if isinstance(booked, Mapping):
            raw = booked.get("odds", booked.get("booking_odds"))
            try:
                if raw is not None and float(raw) > 1.0:
                    played = float(raw)
            except (TypeError, ValueError):
                played = scanned
        leg_tname = (getattr(leg.match, "tournament_name", "") or "").strip()
        if not leg_tname and tid and tid != "mixed":
            leg_tname = tname
        if leg_tname:
            lines.append(f"• <b>{escape_html(leg_tname)}</b>")
        else:
            lines.append("•")
        lines.append(
            f"  {escape_html(leg.match.player_a)} vs {escape_html(leg.match.player_b)}"
        )
        lines.append(f"  Selection: {escape_html(leg.selection)}")
        lines.append(
            f"  {escape_html(format_played_odds_line(played=played, scanned=scanned))}"
        )
        lines.append(
            f"  {escape_html(format_kickoff_line(leg.match.start_time, settings=settings, tz=tz, now=now))}"
        )
    return "\n".join(lines)


def format_clean_legs_message(
    legs: Sequence[CleanLeg],
    *,
    status: str,
    reason: str = "",
    booking_codes: Optional[Sequence[str]] = None,
    tickets: Optional[int] = None,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
    now: Optional[datetime] = None,
) -> str:
    header = "🤖 Klembet Bot — Clean leg(s)"
    blocks = [
        format_clean_leg_block(leg, settings=settings, tz=tz, now=now)
        for leg in legs
    ]
    note = format_scan_ticket_note(
        status=status,
        reason=reason,
        booking_codes=booking_codes,
        tickets=tickets,
    )
    return "\n\n".join([header, *blocks, note])


def select_clean_legs_to_alert(
    legs: Sequence[CleanLeg],
    ledger: Ledger,
    *,
    odds_delta: float = CLEAN_LEG_ODDS_RESEND_DELTA,
    now: Optional[datetime] = None,
    session_date: Optional[str] = None,
    min_minutes_to_start: Optional[float] = None,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
) -> list[CleanLeg]:
    """
    New clean legs for Telegram this scan.

    Skips started matches and legs within the placement kickoff buffer.
    Sends when never alerted this session, previously dropped out of clean
    (inactive), or odds moved by ``odds_delta``+.
    """
    buffer = (
        CLEAN_LEG_ALERT_START_BUFFER_MINUTES
        if min_minutes_to_start is None
        else float(min_minutes_to_start)
    )
    to_send: list[CleanLeg] = []
    for leg in legs:
        if match_has_started(
            leg.match.start_time, now=now, tz=tz, settings=settings
        ):
            continue
        if match_too_close_to_start(
            leg.match.start_time,
            min_minutes=buffer,
            now=now,
            tz=tz,
            settings=settings,
        ):
            continue
        key = clean_leg_alert_key(leg)
        prior = ledger.get_clean_leg_alert(key, session_date=session_date)
        if prior is None or not prior.get("active"):
            to_send.append(leg)
            continue
        try:
            last_odds = float(prior["last_odds"])
        except (TypeError, ValueError, KeyError):
            to_send.append(leg)
            continue
        if abs(float(leg.odds) - last_odds) >= odds_delta:
            to_send.append(leg)
    return to_send


def sync_clean_leg_alert_state(
    legs: Sequence[CleanLeg],
    ledger: Ledger,
    *,
    sent_legs: Optional[Sequence[CleanLeg]] = None,
    now: Optional[datetime] = None,
    session_date: Optional[str] = None,
    min_minutes_to_start: Optional[float] = None,
    settings: Optional[Settings] = None,
    tz: Optional[tzinfo] = None,
) -> None:
    """
    Keep session alert rows in sync with the current clean set.

    - Successfully sent legs: store odds + active.
    - Still-clean legs already alerted (not resent): keep active, leave odds.
    - Legs that left the clean set: deactivate so a later re-clean resends.
    - Never mark a failed/unsent new leg as alerted.
    """
    buffer = (
        CLEAN_LEG_ALERT_START_BUFFER_MINUTES
        if min_minutes_to_start is None
        else float(min_minutes_to_start)
    )
    sent_by_key = {
        clean_leg_alert_key(leg): leg for leg in (sent_legs or [])
    }
    current_keys: set[str] = set()
    for leg in legs:
        if match_has_started(
            leg.match.start_time, now=now, tz=tz, settings=settings
        ):
            continue
        if match_too_close_to_start(
            leg.match.start_time,
            min_minutes=buffer,
            now=now,
            tz=tz,
            settings=settings,
        ):
            continue
        key = clean_leg_alert_key(leg)
        current_keys.add(key)
        if key in sent_by_key:
            ledger.record_clean_leg_alert(
                key,
                selection=leg.selection,
                odds=float(leg.odds),
                session_date=session_date,
                sent=True,
            )
            continue
        prior = ledger.get_clean_leg_alert(key, session_date=session_date)
        if prior is not None and prior.get("active"):
            # Still clean + already alerted: keep active, leave last odds.
            ledger.record_clean_leg_alert(
                key,
                selection=leg.selection,
                odds=float(prior["last_odds"]),
                session_date=session_date,
                sent=False,
            )
    ledger.deactivate_clean_leg_alerts(
        except_keys=list(current_keys),
        session_date=session_date,
    )


class TelegramNotifier:
    def __init__(
        self,
        settings: Settings,
        *,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.settings = settings
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=20.0)

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    @property
    def configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def forward_chat_ids(self) -> list[str]:
        from tt_elite_bot.config import parse_telegram_forward_chat_ids

        return parse_telegram_forward_chat_ids(
            getattr(self.settings, "telegram_forward_chat_ids", None)
        )

    def send_to_chat(
        self,
        chat_id: str,
        text: str,
        *,
        silent: bool = False,
        parse_mode: Optional[str] = "HTML",
    ) -> bool:
        """
        Send ``text`` to one Telegram chat.

        Tries HTML first (for tap-to-copy ``<code>``). On failure, retries once
        as plain text. Never logs the bot token.
        """
        token = (self.settings.telegram_bot_token or "").strip()
        target = str(chat_id or "").strip()
        if not token or not target:
            logger.warning("Telegram send_to_chat skipped (missing token or chat_id)")
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        attempts: list[tuple[Optional[str], str]] = [(parse_mode, text)]
        if parse_mode:
            attempts.append((None, html_to_plain(text)))

        last_exc: Optional[BaseException] = None
        for mode, body in attempts:
            payload: dict[str, Any] = {
                "chat_id": target,
                "text": body,
                "disable_notification": silent,
            }
            if mode:
                payload["parse_mode"] = mode
            try:
                resp = self.client.post(url, json=payload)
                resp.raise_for_status()
                try:
                    data = resp.json()
                except Exception:
                    data = {"ok": True}
                if isinstance(data, dict) and data.get("ok") is False:
                    raise httpx.HTTPError(
                        f"Telegram API ok=false: {data.get('description') or data}"
                    )
                if mode is None and parse_mode:
                    logger.warning(
                        "Telegram HTML send failed; plain-text fallback ok "
                        "chat_id=%s",
                        target,
                    )
                return True
            except httpx.HTTPError as exc:
                last_exc = exc
                continue
        logger.error(
            "Telegram send failed chat_id=%s: %s", target, last_exc
        )
        return False

    def send(self, text: str, *, silent: bool = False) -> bool:
        if not self.configured:
            logger.warning("Telegram not configured; message skipped")
            return False
        return self.send_to_chat(
            str(self.settings.telegram_chat_id), text, silent=silent
        )

    def _forward_placement_message(self, text: str) -> None:
        """
        Best-effort copy of a successful live placement alert to forward chats.

        Failures are logged per chat and never raised.
        """
        for chat_id in self.forward_chat_ids():
            try:
                ok = self.send_to_chat(chat_id, text)
                if not ok:
                    logger.error(
                        "Telegram forward placement failed chat_id=%s", chat_id
                    )
            except Exception as exc:  # pragma: no cover - defensive
                logger.error(
                    "Telegram forward placement error chat_id=%s: %s",
                    chat_id,
                    exc,
                    exc_info=True,
                )

    def alert_session_wall(self, kind: str, detail: str = "") -> bool:
        msg = (
            f"🚨 <b>TT Elite — session wall</b>\n"
            f"Kind: <code>{escape_html(kind)}</code>\n"
            f"{escape_html(detail)}\n"
            f"Action: aborting. Re-run <code>--login</code> manually."
        )
        return self.send(msg)

    def alert_kill_switch(self, streak: int, reason: str) -> bool:
        msg = (
            f"🛑 <b>TT Elite — 5R KILL SWITCH</b>\n"
            f"Consecutive losses: <b>{escape_html(streak)}</b>\n"
            f"Reason: {escape_html(reason)}\n"
            f"Resume only with <code>--reset-kill-switch</code>."
        )
        return self.send(msg)

    def alert_booking(
        self,
        *,
        booking_code: str,
        stake_ngn: float,
        ticket: AccaTicket,
        mode: str,
        dry_run: bool,
        kind: Optional[str] = None,
        played_legs: Optional[Sequence[Mapping[str, Any]]] = None,
        played_total_odds: Optional[float] = None,
        forward: Optional[bool] = None,
    ) -> bool:
        """
        Booking / placed-ticket alert (main chat + optional forward chats).

        ``played_legs`` / ``played_total_odds`` should be betslip prices at
        placement when available; otherwise scan-time ticket odds are used.

        Forward/group copies omit stake and potential return (no ₦ amounts).
        By default forwards only when ``dry_run`` is False; pass ``forward=True``
        to also forward paper bookings (e.g. owner place_accas=off in live mode).
        """
        common = dict(
            booking_code=booking_code,
            stake_ngn=stake_ngn,
            ticket=ticket,
            mode=mode,
            dry_run=dry_run,
            kind=kind,
            played_legs=played_legs,
            played_total_odds=played_total_odds,
            settings=self.settings,
        )
        main_text = format_booking_alert_message(**common, include_stake=True)
        ok = self.send(main_text)
        # Forward chats: successful live placements by default (never PASS /
        # clean-leg / settlements). Owner paper-booked accas may opt in via
        # ``forward=True``. Failures must not affect the main alert.
        do_forward = (not dry_run) if forward is None else bool(forward)
        if ok and do_forward:
            forward_text = format_booking_alert_message(
                **common, include_stake=False
            )
            self._forward_placement_message(forward_text)
        return ok

    def alert_booking_code_missing(
        self,
        *,
        sportybet_ticket_id: Optional[str] = None,
        local_ticket_id: Optional[str] = None,
        bet_type: str = "",
    ) -> bool:
        """
        Owner-chat-only notice when the success-modal booking code was missed.

        Never forwards to group chats. Includes SportyBet ticket ID when known
        so settlement / duplicate prevention can continue without a fake code.
        """
        sb = str(sportybet_ticket_id or "").strip()
        local = str(local_ticket_id or "").strip()
        kind = (bet_type or "").strip().lower()
        lines = [
            "⚠️ <b>TT Elite — booking code not captured</b>",
        ]
        if kind:
            lines.append(f"Bet type: <code>{escape_html(kind)}</code>")
        if sb:
            lines.append(
                f"Ticket ID: <code>{escape_html(sb)}</code>"
            )
        elif local:
            lines.append(
                f"Local ticket: <code>{escape_html(local)}</code>"
            )
        else:
            lines.append("Ticket ID: <i>not available yet</i>")
        lines.append(
            "Bet was placed on SportyBet; share code was not read from the "
            "success modal. No group message sent."
        )
        # Owner / main chat only — do not call _forward_placement_message.
        return self.send("\n".join(lines))

    def maybe_alert_pass(self, result: StrategyResult) -> bool:
        if self.settings.silent_on_pass:
            return False
        return self.send(f"PASS window: {result.reason}", silent=True)

    def alert_clean_legs(
        self,
        result: StrategyResult,
        ledger: Ledger,
        *,
        status: Optional[str] = None,
        reason: Optional[str] = None,
        booking_codes: Optional[Sequence[str]] = None,
        now: Optional[datetime] = None,
        session_date: Optional[str] = None,
    ) -> bool:
        """
        Notify on new clean legs for this session (PASS or QUALIFY).

        Never raises — failures are logged and return False so scans continue.
        Sends nothing when there are no new clean legs to report.
        """
        try:
            if not getattr(self.settings, "telegram_clean_leg_alerts", True):
                return False
            legs = list(result.clean_legs or [])
            buffer = float(
                getattr(
                    self.settings,
                    "min_minutes_to_start_for_placement",
                    CLEAN_LEG_ALERT_START_BUFFER_MINUTES,
                )
                or CLEAN_LEG_ALERT_START_BUFFER_MINUTES
            )
            to_send = select_clean_legs_to_alert(
                legs,
                ledger,
                now=now,
                session_date=session_date,
                min_minutes_to_start=buffer,
                settings=self.settings,
            )
            sent_legs: list[CleanLeg] = []
            sent_ok = False
            if to_send:
                text = format_clean_legs_message(
                    to_send,
                    status=status or result.status,
                    reason=reason if reason is not None else result.reason,
                    booking_codes=booking_codes,
                    tickets=len(result.tickets or []),
                    settings=self.settings,
                    now=now,
                )
                sent_ok = self.send(text)
                if sent_ok:
                    sent_legs = list(to_send)
                else:
                    logger.error(
                        "Clean-leg Telegram alert send failed; scan continues"
                    )

            sync_clean_leg_alert_state(
                legs,
                ledger,
                sent_legs=sent_legs,
                now=now,
                session_date=session_date,
                min_minutes_to_start=buffer,
                settings=self.settings,
            )
            return sent_ok
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("Clean-leg Telegram alert failed: %s", exc, exc_info=True)
            return False

    def alert_error(self, title: str, detail: str) -> bool:
        return self.send(f"⚠️ <b>{title}</b>\n{detail}")

    def alert_placement_issue(
        self,
        *,
        reason_code: str,
        detail: str,
        legs: Optional[list[str]] = None,
        next_action: str = "",
    ) -> bool:
        """Alert on failed / skipped / paused live auto-placement."""
        lines = [
            f"⚠️ <b>TT Elite — placement {reason_code}</b>",
            detail.strip() or reason_code,
        ]
        if legs:
            lines.append("")
            lines.append("<b>Legs</b>:")
            for leg in legs:
                lines.append(f"• {leg}")
        if next_action:
            lines.append("")
            lines.append(f"<b>Next</b>: {next_action}")
        return self.send("\n".join(lines))
