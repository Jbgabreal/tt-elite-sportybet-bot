"""SportyBet Nigeria UI selectors — tunable via --inspect-selectors.

Playwright rule: never mix CSS selectors and text=/text= engines inside one
comma-separated string. Compose multi-engine matches with locate_any() / .or_().
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

def _split_selector_list(selector: str) -> list[str]:
    """
    Split a comma-separated Playwright selector list without breaking commas
    that live inside ``text=/.../`` regex bodies (e.g. ``text=/A, B|C/i``).
    """
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(selector)
    while i < n:
        ch = selector[i]
        if ch == "," and not _inside_text_regex(selector, i):
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _inside_text_regex(selector: str, comma_index: int) -> bool:
    """True when comma_index sits inside a text=/.../ or text='...' body."""
    before = selector[:comma_index]
    matches = list(
        re.finditer(
            r"(?:text=|:text-matches\(\s*)(/|'|\")",
            before,
        )
    )
    if not matches:
        return False
    m = matches[-1]
    closer = m.group(1)
    start = m.end()
    j = start
    while j < len(selector):
        if selector[j] == "\\" and j + 1 < len(selector):
            j += 2
            continue
        if selector[j] == closer:
            return comma_index < j
        j += 1
    return True


def is_mixed_engine_selector(selector: str) -> bool:
    """
    Return True if ``selector`` mixes CSS with text=/text= in one comma list.

    Playwright parses comma-separated lists as a single CSS selector, so a
    CSS fragment followed by a text= engine in the same list raises
    ``Unexpected token "="``.
    """
    if not selector or "," not in selector:
        return False
    parts = _split_selector_list(selector)
    if len(parts) < 2:
        return False

    def _is_text_engine(part: str) -> bool:
        p = part.strip()
        return p.startswith("text=") or p.startswith(":text")

    def _is_css_engine(part: str) -> bool:
        p = part.strip()
        if not p:
            return False
        if _is_text_engine(p):
            return False
        if p.startswith("xpath=") or p.startswith("internal:"):
            return False
        # Chained engines like ``text=Foo >> xpath=..`` are OK as one part.
        if ">>" in p and _is_text_engine(p.split(">>", 1)[0].strip()):
            return False
        return True

    has_text = any(_is_text_engine(p) for p in parts)
    has_css = any(_is_css_engine(p) for p in parts)
    return has_text and has_css


def assert_selector_engines_ok(selector: str, *, name: str = "") -> None:
    """Raise ValueError when a selector mixes incompatible engines."""
    if is_mixed_engine_selector(selector):
        label = f" ({name})" if name else ""
        raise ValueError(
            f"Illegal mixed-engine Playwright selector{label}: {selector!r}. "
            "Split into CSS-only and text-only parts and compose with .or_() "
            "/ get_by_text()."
        )


def locate_any(
    page: Any,
    *,
    css: Sequence[str] = (),
    text: Optional[str] = None,
    text_re: Optional[str] = None,
    text_flags: int = re.IGNORECASE,
):
    """
    Build a Playwright locator from CSS fragments and/or a text match.

    Each CSS string must be pure CSS (comma-lists of CSS-only are fine).
    Text matches use ``get_by_text`` / regex — never spliced into the CSS string.
    """
    locator = None
    for sel in css:
        if not sel:
            continue
        assert_selector_engines_ok(sel)
        loc = page.locator(sel)
        locator = loc if locator is None else locator.or_(loc)

    if text_re:
        flags = text_flags
        # Allow callers to embed inline flags like (?i) instead.
        pattern = re.compile(text_re, flags) if flags else re.compile(text_re)
        loc = page.get_by_text(pattern)
        locator = loc if locator is None else locator.or_(loc)
    elif text:
        loc = page.get_by_text(text, exact=False)
        locator = loc if locator is None else locator.or_(loc)

    if locator is None:
        raise ValueError("locate_any requires at least one css/text/text_re argument")
    return locator


# Default Book-control labels observed on SportyBet NG (desktop).
DEFAULT_BOOK_BET_LABELS: tuple[str, ...] = (
    "Book Bet",
    "Book a Bet",
    "Booking Code",
    "Book",
)
DEFAULT_BOOKING_CODE_LABELS: tuple[str, ...] = (
    "Booking Code",
    "Book Code",
    "Your Code",
    "Code",
)


def labels_to_anchored_regex(labels: Sequence[str]) -> str:
    """
    Build an anchored alternation regex from human labels.

    Each label is escaped and wrapped as ``^…$`` so ``Book`` does not match
    ``Place Bet`` / ``Booking Code`` unless those labels are listed explicitly.
    """
    parts: list[str] = []
    seen: set[str] = set()
    for raw in labels:
        label = " ".join(str(raw or "").split())
        if not label:
            continue
        key = label.casefold()
        if key in seen:
            continue
        seen.add(key)
        parts.append(re.escape(label))
    if not parts:
        parts = [re.escape(x) for x in DEFAULT_BOOK_BET_LABELS]
    return r"^(?:" + "|".join(parts) + r")$"


def book_bet_label_matches(text: str, labels: Sequence[str] | None = None) -> bool:
    """True when ``text`` equals one of the configured Book-control labels."""
    pattern = re.compile(
        labels_to_anchored_regex(labels or DEFAULT_BOOK_BET_LABELS),
        re.IGNORECASE,
    )
    return bool(pattern.match(" ".join(str(text or "").split())))


@dataclass
class SportyBetSelectors:
    """
    Central page-object selectors. SportyBet DOM drifts; keep these editable.
    Prefer data attributes / stable class fragments where possible.

    Multi-engine targets are stored as separate CSS tuples + text regexes and
    composed at runtime via ``locate_*`` helpers / ``locate_any``.
    """

    # Auth / session walls (single-engine strings are fine)
    login_button: str = "text=Login"
    login_modal: str = "[class*='login'], [class*='Login']"
    captcha_wall: str = "text=/captcha|verify you are human/i"
    otp_wall: str = "text=/otp|verification code|one-time/i"

    # Balance: CSS class/data-op OR visible NGN/₦ text — composed with .or_()
    balance_css: tuple[str, ...] = (
        "[data-op='balance']",
        "[class*='balance']",
        "[class*='Balance']",
    )
    balance_text_re: str = r"NGN|₦"

    # Balance show/hide "eye" toggle (SportyBet NG desktop header, from the
    # public site bundle): the header renders
    #   div.m-info > div.m-balance-gift-cluster > div.m-bablance-wrapper
    #     > span#j_balance.m-text.m-balance
    #     + i#j_toggleBalance.m-icon-toggle[.on]
    #     + i#j_refreshBalance.m-icon-refresh
    # ("m-bablance-wrapper" is SportyBet's own spelling). ``on`` on the toggle
    # means the balance is shown; without ``on`` it renders "NGN ******".
    # Every candidate MUST be scoped to the balance wrapper so the click can
    # never land on the refresh icon or any bet-slip / Cashout / Delete /
    # Place / Book control.
    balance_widget_css: tuple[str, ...] = (
        "#j_page_header .m-bablance-wrapper",
        ".m-login-bar .m-bablance-wrapper",
        ".m-bablance-wrapper",
        "#j_page_header .m-info .m-balance-gift-cluster",
    )
    balance_eye_toggle_css: tuple[str, ...] = (
        "#j_toggleBalance",
        "i.m-icon-toggle",
    )

    # Tournament / match list — prefer real SportyBet row classes
    match_row: str = (
        "div.m-table-row.m-content-row.match-row, "
        "div[class*='m-table-row'][class*='match-row'], "
        "div[class*='m-table-row'][class*='m-content-row']"
    )
    team_name: str = (
        ".home-team, .away-team, "
        "[class*='home-team'], [class*='away-team'], "
        "[class*='team'], [class*='participant'], [class*='player']"
    )
    # Prefer outcome *containers* / buttons. Do NOT use bare [class*='m-outcome']
    # alone — that also matches nested ``m-outcome-odds`` spans and duplicates
    # Side 1's price as Side 2 (Home, Home instead of Home, Away).
    odds_button: str = (
        "button[class*='odd'], "
        "div.m-outcome, "
        ".m-outcome, "
        "[class='m-outcome'], "
        "span.m-outcome-odds"
    )
    kickoff_time: str = "[class*='time'], [class*='clock'], time"

    # Betslip
    betslip_panel: str = (
        "#j_betslip, [class*='betslip'], [class*='BetSlip'], "
        "[class*='bet-slip'], #betslip"
    )
    # Hidden print clone — never count its .m-bet-item rows as live selections.
    betslip_print_exclude: str = "#j_betslips_print, [id*='betslips_print']"
    # Primary SportyBet NG rows (Dec 2026 confirm overlay capture).
    betslip_leg_primary_css: tuple[str, ...] = (
        "#j_betslip .m-list .m-item",
        ".m-betslip .m-list .m-item",
        "#j_betslip .m-item",
    )
    # Row containers for selections. Prefer specific classes; keep broad
    # fallbacks for SportyBet NG DOM drift (no Remove-all UI on some builds).
    # NOTE: do NOT use bare [class*='bet-item'] — it matches hidden print clones.
    betslip_leg: str = (
        "#j_betslip .m-list .m-item, "
        ".m-betslip .m-list .m-item, "
        "[class*='bet-slip'] [class*='selection'], "
        "[class*='betslip'] [class*='selection'], "
        "[class*='BetSlip'] [class*='selection'], "
        "[class*='bs-item'], "
        "[class*='betslip-item'], "
        "[class*='bet-slip-item'], "
        "#betslip [class*='selection'], "
        "#j_betslip [class*='selection']"
    )
    # Relative CSS used when already scoped under ``betslip_panel``.
    # Prefer .m-list .m-item; avoid [class*='bet-item'] (print section).
    betslip_leg_relative_css: tuple[str, ...] = (
        ".m-list .m-item",
        ".m-item",
        "[class*='selection']",
        "[class*='bs-item']",
        "[class*='betslip-item']",
        "[class*='bet-slip-item']",
        "[class*='slip-item']",
        "[data-op='selection']",
        "[data-op='betslipSelection']",
    )
    betslip_odds: str = (
        ".m-item-odds .m-text-main, "
        "[class*='m-item-odds'] [class*='m-text-main'], "
        "[class*='odds'], [class*='odd-value']"
    )
    betslip_leg_team: str = (
        ".m-item-team, [class*='m-item-team'], [class*='team']"
    )
    betslip_total_odds: str = "text=/Total Odds|total odds/i >> xpath=.."
    # SportyBet NG live DOM (Dec 2026): ``#j_stake_0 input.m-input`` under
    # ``.m-stake`` with placeholder ``min. 10`` (type="input", not tel/text).
    stake_input_css: tuple[str, ...] = (
        "[id^='j_stake_'] input",
        ".m-stake input.m-input",
        ".m-stake input",
        "input.m-input.fs-exclude",
        "input[placeholder*='min.']",
        "input[class*='stake']",
        "input[placeholder*='Stake']",
        "input[type='tel'][class*='amount']",
    )
    # Comma CSS list kept for ``as_dict`` / page.locator callers.
    stake_input: str = (
        "[id^='j_stake_'] input, "
        ".m-stake input.m-input, "
        ".m-stake input, "
        "input.m-input.fs-exclude, "
        "input[placeholder*='min.'], "
        "input[class*='stake'], "
        "input[placeholder*='Stake'], "
        "input[type='tel'][class*='amount']"
    )
    stake_error_tips: str = (
        ".m-error-tips, [class*='m-error-tips'], [class*='error-tips']"
    )
    potential_win: str = (
        "[class*='potential-win'], [class*='PotentialWin'], "
        "[class*='potential'], [class*='to-win'], [class*='towin']"
    )

    # Clear slip: text labels OR CSS hooks — composed with .or_()
    remove_all_text_re: str = r"Remove All|Clear All|Delete All"
    remove_all_css: tuple[str, ...] = (
        "button[class*='remove-all']",
        "[data-op='removeAll']",
    )
    # Confirm dialog after Remove All (SportyBet NG often shows Yes/OK/Confirm)
    remove_confirm_text_re: str = (
        r"^Yes$|^OK$|^Confirm$|^Continue$|^Remove$|^Delete$"
    )
    remove_confirm_css: tuple[str, ...] = (
        "[class*='modal'] button[class*='confirm']",
        "[class*='dialog'] button[class*='confirm']",
        "[class*='popover'] button[class*='confirm']",
        "[data-op='confirm']",
        "button[class*='btn-confirm']",
    )
    # Per-leg × / trash. Prefer scoped use via locate_betslip_leg_remove(root=panel).
    # Absolute forms kept for page-wide .or_() fallbacks; relative forms for rows.
    betslip_leg_remove_css: tuple[str, ...] = (
        "[class*='bet-slip'] [class*='selection'] [class*='close']",
        "[class*='bet-slip'] [class*='selection'] [class*='remove']",
        "[class*='bet-slip'] [class*='selection'] [class*='delete']",
        "[class*='betslip'] [class*='selection'] [class*='close']",
        "[class*='betslip'] [class*='selection'] [class*='remove']",
        "[class*='betslip'] [class*='selection'] [class*='delete']",
        "[class*='bs-item'] [class*='close']",
        "[class*='bs-item'] [class*='remove']",
        "[class*='bs-item'] [class*='delete']",
        "[class*='bs-item'] button[aria-label*='remove' i]",
        "[class*='bs-item'] button[aria-label*='delete' i]",
        "[class*='bs-item'] button[aria-label*='close' i]",
        "[class*='betslip'] [class*='selection'] [class*='icon-close']",
        "[class*='selection'] [class*='icon-close']",
        "[data-op='removeSelection']",
    )
    # Relative to a single selection row (never the left market panel).
    betslip_row_remove_css: tuple[str, ...] = (
        "[class*='close']",
        "[class*='delete']",
        "[class*='remove']",
        "[class*='icon-close']",
        "button[aria-label*='remove' i]",
        "button[aria-label*='delete' i]",
        "button[aria-label*='close' i]",
        "[aria-label*='remove' i]",
        "[aria-label*='delete' i]",
        "[aria-label*='close' i]",
        "[data-op='removeSelection']",
        "button:has(svg)",
        "[role='button']:has(svg)",
    )
    # Expand / focus the betslip drawer and Betslip tab (vs Cashout / My Bets)
    betslip_tab_text_re: str = r"^Betslip$|^Bet Slip$|^Bet$|^Slip$"
    # Accumulators use the Multiple tab (Singles hides shared Book / Place chrome).
    multiple_tab_text_re: str = r"^Multiple$|^Multi$|^Accumulator$|^Acca$"
    betslip_trigger_css: tuple[str, ...] = (
        "[class*='betslip'] [class*='trigger']",
        "[class*='bet-slip'] [class*='trigger']",
        "[class*='betslip-entry']",
        "[data-op='betslip']",
        "[class*='mini-betslip']",
        "button[class*='betslip']",
    )

    # Book / place — resilient label chain. Live SportyBet NG uses a small
    # "Book Bet" text link under Place Bet (not always "Book a Bet").
    book_bet_labels: tuple[str, ...] = DEFAULT_BOOK_BET_LABELS
    book_a_bet_text_re: str = labels_to_anchored_regex(DEFAULT_BOOK_BET_LABELS)
    # Kept for inspect / legacy page.locator callers; prefer locate_book_a_bet().
    book_a_bet: str = (
        "text=/" + labels_to_anchored_regex(DEFAULT_BOOK_BET_LABELS) + "/i"
    )
    book_a_bet_css: tuple[str, ...] = (
        "[data-op='bookBet']",
        "[data-op='book-bet']",
        "[data-op='bookABet']",
        "a[class*='book-bet']",
        "button[class*='book-bet']",
        "a[class*='bookBet']",
        "button[class*='bookBet']",
        "[class*='book-a-bet']",
        "[class*='booking-code-btn']",
        "[class*='btn-book']",
    )
    booking_code_labels: tuple[str, ...] = DEFAULT_BOOKING_CODE_LABELS
    booking_code_css: tuple[str, ...] = (
        "[class*='booking'] [class*='code']",
        "[class*='booking-code']",
        "[class*='bookingCode']",
        "[data-op='bookingCode']",
        "[class*='share-code']",
    )
    # Page-wide text match requires a digit so chrome words (TENNIS, …) never
    # match. All-letter SportyBet codes are found via CSS nodes inside the
    # booking/success modal or label-anchored text extraction.
    booking_code_text_re: str = r"^(?=[A-Z0-9]*\d)[A-Z0-9]{6}$"
    # Booking Code popup that overlays the betslip after Book Bet.
    booking_modal_css: tuple[str, ...] = (
        "[class*='booking-modal']",
        "[class*='bookingModal']",
        "[class*='booking'][class*='modal']",
        "[class*='modal'][class*='booking']",
        "[class*='share-code-modal']",
        "[data-op='bookingModal']",
        "#booking-modal",
    )
    # Close the booking-code modal after capturing the code (text OR CSS).
    booking_modal_close_text_re: str = r"^Close$|^OK$|^Done$|^Got it$"
    booking_modal_close_css: tuple[str, ...] = (
        "[class*='booking'] [class*='close']",
        "[class*='booking-modal'] [class*='close']",
        "[class*='booking-modal'] [class*='icon-close']",
        "[class*='bookingModal'] [class*='close']",
        "[class*='modal'][class*='booking'] button",
        "[class*='modal'][class*='booking'] [class*='close']",
        ".booking-modal .modal-close",
        ".booking-modal button[aria-label*='close' i]",
        "[class*='booking-modal'] button[aria-label*='close' i]",
        "[class*='modal'] button[aria-label*='close' i]",
        "[data-op='closeBookingModal']",
    )
    # Cookie / promo overlays that can cover the betslip Book control.
    overlay_dismiss_text_re: str = (
        r"^Accept( All)?$|^Agree$|^I Agree$|^Got it$|^OK$|"
        r"^Close$|^No[, ]?thanks$|^Not now$|^Dismiss$|^Continue$"
    )
    overlay_dismiss_css: tuple[str, ...] = (
        "[class*='cookie'] button",
        "[id*='cookie'] button",
        "[class*='consent'] button",
        "[class*='promo'] [class*='close']",
        "[class*='banner'] [class*='close']",
        "[aria-label*='close' i][class*='cookie']",
        "[aria-label*='dismiss' i]",
    )
    place_bet_css: tuple[str, ...] = (
        "button[data-op='desktop-betslip-place-bet-button']",
        "[data-op='desktop-betslip-place-bet-button']",
        "button[data-op*='place-bet' i]",
    )
    place_bet: str = "text=/^Place Bet$|^Confirm Bet$/i"
    confirm_bet_css: tuple[str, ...] = (
        "button[data-op='desktop-betslip-confirm-button']",
        "[data-op='desktop-betslip-confirm-button']",
        ".m-comfirm-wrapper button[data-op*='confirm' i]",
        "[class*='comfirm'] button[data-op*='confirm' i]",
        "[class*='confirm-wrapper'] button[data-op*='confirm' i]",
    )
    confirm_bet: str = "text=/^Confirm( Bet)?$/i"
    confirm_overlay_css: tuple[str, ...] = (
        ".m-comfirm-wrapper",
        "[class*='comfirm-wrapper']",
        "[class*='confirm-wrapper']",
        "[class*='m-confirm']",
    )
    confirm_money: str = (
        ".m-comfirm-wrapper .m-money, "
        "[class*='comfirm'] .m-money, "
        "[class*='confirm'] .m-money"
    )
    success_toast: str = (
        "text=/Bet Successful|success|placed|accepted|ticket/i"
    )
    # Post-Confirm success / share modal that carries the booking code.
    success_modal_css: tuple[str, ...] = (
        "[class*='success'][class*='modal']",
        "[class*='bet-success']",
        "[class*='place-success']",
        "[class*='ticket-success']",
        "[class*='share'][class*='modal']",
        "[class*='share-code']",
        "[class*='booking'][class*='modal']",
        "[class*='booking-modal']",
        "[data-op='bookingModal']",
        "[data-op='successModal']",
    )
    success_modal_text_re: str = (
        r"Bet Successful|Booking Code|Share|Ticket ID|Ticket No"
    )
    open_bets: str = "text=/Open Bets|My Bets/i"
    # Betslip selection counter / badge (best-effort)
    betslip_count_css: tuple[str, ...] = (
        "[class*='betslip'] [class*='count']",
        "[class*='bet-slip'] [class*='count']",
        "[class*='bs-count']",
        "[data-op='betslipCount']",
    )

    # Inspection helpers
    extra: dict[str, str] = field(default_factory=dict)

    # --- composed locators -------------------------------------------------

    def locate_balance(self, page: Any):
        return locate_any(
            page, css=self.balance_css, text_re=self.balance_text_re
        )

    def locate_stake_input(self, page: Any, *, root: Any = None):
        """Stake amount field; prefer ``root`` = betslip panel when available."""
        target = root if root is not None else page
        return locate_any(target, css=self.stake_input_css)

    def locate_place_bet(self, page: Any, *, root: Any = None):
        target = root if root is not None else page
        return locate_any(
            target, css=self.place_bet_css, text_re=r"^Place Bet$|^Confirm Bet$"
        )

    def locate_confirm_bet(self, page: Any, *, root: Any = None):
        target = root if root is not None else page
        return locate_any(
            target, css=self.confirm_bet_css, text_re=r"^Confirm( Bet)?$"
        )

    def locate_confirm_overlay(self, page: Any, *, root: Any = None):
        target = root if root is not None else page
        return locate_any(target, css=self.confirm_overlay_css)

    def locate_remove_all(self, page: Any):
        return locate_any(
            page, css=self.remove_all_css, text_re=self.remove_all_text_re
        )

    def locate_remove_confirm(self, page: Any):
        return locate_any(
            page,
            css=self.remove_confirm_css,
            text_re=self.remove_confirm_text_re,
        )

    def locate_betslip_leg_remove(self, page: Any, *, root: Any = None):
        """
        Per-leg × / trash locators.

        Pass ``root`` (betslip panel locator) to avoid clicking market-panel
        close icons outside the slip.
        """
        target = root if root is not None else page
        return locate_any(target, css=self.betslip_leg_remove_css)

    def locate_betslip_row_remove(self, row: Any):
        """× / trash controls scoped to a single betslip selection row."""
        return locate_any(row, css=self.betslip_row_remove_css)

    def locate_betslip_tab(self, page: Any):
        return locate_any(page, text_re=self.betslip_tab_text_re)

    def locate_multiple_tab(self, page: Any):
        return locate_any(page, text_re=self.multiple_tab_text_re)

    def locate_betslip_trigger(self, page: Any):
        return locate_any(page, css=self.betslip_trigger_css)

    def locate_overlay_dismiss(self, page: Any):
        return locate_any(
            page,
            css=self.overlay_dismiss_css,
            text_re=self.overlay_dismiss_text_re,
        )

    def locate_booking_code(self, page: Any, *, root: Any = None):
        """Locate booking-code nodes; pass ``root`` to scope to a modal."""
        target = root if root is not None else page
        return locate_any(
            target,
            css=self.booking_code_css,
            text_re=self.booking_code_text_re,
        )

    def locate_booking_modal(self, page: Any):
        return locate_any(page, css=self.booking_modal_css)

    def locate_success_modal(self, page: Any):
        """Post-place success / share modal (also matches booking modal CSS)."""
        return locate_any(
            page,
            css=self.success_modal_css,
            text_re=self.success_modal_text_re,
        )

    def locate_booking_modal_close(self, page: Any, *, root: Any = None):
        target = root if root is not None else page
        return locate_any(
            target,
            css=self.booking_modal_close_css,
            text_re=self.booking_modal_close_text_re,
        )

    def locate_betslip_count(self, page: Any):
        return locate_any(page, css=self.betslip_count_css)

    def book_bet_pattern(self) -> re.Pattern[str]:
        """Compiled case-insensitive label matcher for the Book control."""
        return re.compile(self.book_a_bet_text_re, re.IGNORECASE)

    def _book_control_chain(self, scope: Any, pattern: re.Pattern[str]):
        """Compose role + text + CSS locators for one scope (page or betslip)."""
        locator = None
        try:
            link = scope.get_by_role("link", name=pattern)
            locator = link if locator is None else locator.or_(link)
        except Exception:
            pass
        try:
            btn = scope.get_by_role("button", name=pattern)
            locator = btn if locator is None else locator.or_(btn)
        except Exception:
            pass
        try:
            txt = scope.get_by_text(pattern)
            locator = txt if locator is None else locator.or_(txt)
        except Exception:
            pass
        for sel in self.book_a_bet_css:
            if not sel:
                continue
            try:
                assert_selector_engines_ok(sel)
                css_loc = scope.locator(sel)
                locator = css_loc if locator is None else locator.or_(css_loc)
            except Exception:
                continue
        return locator

    def locate_book_a_bet(self, page: Any, *, within_betslip: bool = True):
        """
        Resilient Book-control locator: betslip-scoped role/text/CSS chain.

        Prefer link/button roles (live NG renders a "Book Bet" text link), then
        text regex, then known CSS/data hooks. Never matches Place Bet.
        """
        pattern = self.book_bet_pattern()
        if within_betslip:
            try:
                panel = page.locator(self.betslip_panel)
                if panel.count() > 0:
                    scoped = self._book_control_chain(panel.first, pattern)
                    if scoped is not None:
                        try:
                            if scoped.count() > 0:
                                return scoped
                        except Exception:
                            return scoped
            except Exception:
                pass

        page_loc = self._book_control_chain(page, pattern)
        if page_loc is not None:
            return page_loc
        # Absolute fallback: page text regex via legacy single-engine string.
        return page.locator(self.book_a_bet)

    @classmethod
    def from_settings(cls, settings: Any) -> "SportyBetSelectors":
        """Apply configurable Book / booking-code label patterns from Settings."""
        book_fn = getattr(settings, "book_bet_labels_list", None)
        code_fn = getattr(settings, "booking_code_labels_list", None)
        book_labels = tuple(book_fn()) if callable(book_fn) else DEFAULT_BOOK_BET_LABELS
        code_labels = (
            tuple(code_fn()) if callable(code_fn) else DEFAULT_BOOKING_CODE_LABELS
        )
        if not book_labels:
            book_labels = DEFAULT_BOOK_BET_LABELS
        if not code_labels:
            code_labels = DEFAULT_BOOKING_CODE_LABELS
        text_re = labels_to_anchored_regex(book_labels)
        return cls(
            book_bet_labels=book_labels,
            booking_code_labels=code_labels,
            book_a_bet_text_re=text_re,
            book_a_bet=f"text=/{text_re}/i",
        )

    def as_dict(self) -> dict[str, str]:
        """Flat map for --inspect-selectors (each value is a single-engine string)."""
        data = {
            "login_button": self.login_button,
            "login_modal": self.login_modal,
            "captcha_wall": self.captcha_wall,
            "otp_wall": self.otp_wall,
            # Inspect each CSS part separately; text is listed on its own key.
            "balance_display_css": ", ".join(self.balance_css),
            "balance_display_text": f"text=/{self.balance_text_re}/",
            "match_row": self.match_row,
            "team_name": self.team_name,
            "odds_button": self.odds_button,
            "kickoff_time": self.kickoff_time,
            "betslip_panel": self.betslip_panel,
            "betslip_leg": self.betslip_leg,
            "betslip_odds": self.betslip_odds,
            "betslip_total_odds": self.betslip_total_odds,
            "stake_input": self.stake_input,
            "remove_all_css": ", ".join(self.remove_all_css),
            "remove_all_text": f"text=/{self.remove_all_text_re}/i",
            "remove_confirm_css": ", ".join(self.remove_confirm_css),
            "remove_confirm_text": f"text=/{self.remove_confirm_text_re}/i",
            "betslip_leg_remove_css": ", ".join(self.betslip_leg_remove_css),
            "betslip_tab_text": f"text=/{self.betslip_tab_text_re}/i",
            "multiple_tab_text": f"text=/{self.multiple_tab_text_re}/i",
            "betslip_trigger_css": ", ".join(self.betslip_trigger_css),
            "book_a_bet": self.book_a_bet,
            "book_a_bet_css": ", ".join(self.book_a_bet_css),
            "booking_code_css": ", ".join(self.booking_code_css),
            "booking_code_text": f"text=/{self.booking_code_text_re}/",
            "booking_modal_close_css": ", ".join(self.booking_modal_close_css),
            "booking_modal_close_text": f"text=/{self.booking_modal_close_text_re}/i",
            "overlay_dismiss_css": ", ".join(self.overlay_dismiss_css),
            "overlay_dismiss_text": f"text=/{self.overlay_dismiss_text_re}/i",
            "betslip_count_css": ", ".join(self.betslip_count_css),
            "place_bet": self.place_bet,
            "confirm_bet": self.confirm_bet,
            "success_toast": self.success_toast,
            "open_bets": self.open_bets,
        }
        data.update(self.extra)
        for name, sel in data.items():
            assert_selector_engines_ok(sel, name=name)
        return data


DEFAULT_SELECTORS = SportyBetSelectors()
