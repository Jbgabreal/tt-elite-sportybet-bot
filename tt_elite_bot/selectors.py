"""SportyBet Nigeria UI selectors — tunable via --inspect-selectors."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SportyBetSelectors:
    """
    Central page-object selectors. SportyBet DOM drifts; keep these editable.
    Prefer data attributes / stable class fragments where possible.
    """

    # Auth / session walls
    login_button: str = "text=Login"
    login_modal: str = "[class*='login'], [class*='Login']"
    captcha_wall: str = "text=/captcha|verify you are human/i"
    otp_wall: str = "text=/otp|verification code|one-time/i"
    balance_display: str = (
        "[class*='balance'], [class*='Balance'], [data-op='balance'], "
        "text=/NGN|₦/"
    )

    # Tournament / match list
    match_row: str = (
        "[class*='match'], [class*='Match'], .match-league-wrap tr, "
        "div[class*='m-table-row']"
    )
    team_name: str = "[class*='team'], [class*='participant'], [class*='player']"
    odds_button: str = "button[class*='odd'], [class*='m-outcome'], span[class*='odd']"
    kickoff_time: str = "[class*='time'], [class*='clock'], time"

    # Betslip
    betslip_panel: str = "[class*='betslip'], [class*='BetSlip'], #betslip"
    betslip_leg: str = "[class*='bet-slip'] [class*='selection'], [class*='bs-item']"
    betslip_odds: str = "[class*='odds'], [class*='odd-value']"
    betslip_total_odds: str = (
        "text=/Total Odds|total odds/i >> xpath=.."
    )
    stake_input: str = (
        "input[class*='stake'], input[placeholder*='Stake'], "
        "input[type='tel'][class*='amount']"
    )
    remove_all: str = (
        "text=/Remove All|Clear All|Delete All/i, "
        "button[class*='remove-all'], [data-op='removeAll']"
    )
    book_a_bet: str = "text=/Book a Bet|Booking Code/i"
    booking_code_value: str = (
        "[class*='booking'] [class*='code'], [class*='booking-code'], "
        "text=/^[A-Z0-9]{6}$/"
    )
    place_bet: str = "text=/Place Bet|Confirm Bet/i"
    confirm_bet: str = "text=/Confirm/i"
    success_toast: str = "text=/success|placed|accepted/i"

    # Inspection helpers
    extra: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, str]:
        data = {
            "login_button": self.login_button,
            "login_modal": self.login_modal,
            "captcha_wall": self.captcha_wall,
            "otp_wall": self.otp_wall,
            "balance_display": self.balance_display,
            "match_row": self.match_row,
            "team_name": self.team_name,
            "odds_button": self.odds_button,
            "kickoff_time": self.kickoff_time,
            "betslip_panel": self.betslip_panel,
            "betslip_leg": self.betslip_leg,
            "betslip_odds": self.betslip_odds,
            "betslip_total_odds": self.betslip_total_odds,
            "stake_input": self.stake_input,
            "remove_all": self.remove_all,
            "book_a_bet": self.book_a_bet,
            "booking_code_value": self.booking_code_value,
            "place_bet": self.place_bet,
            "confirm_bet": self.confirm_bet,
            "success_toast": self.success_toast,
        }
        data.update(self.extra)
        return data


DEFAULT_SELECTORS = SportyBetSelectors()
