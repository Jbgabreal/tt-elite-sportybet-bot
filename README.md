# TT Elite SportyBet Bot

Standalone **Python 3.11+ / Playwright** desktop automation for SportyBet Nigeria table tennis (TT Elite). It builds **accumulators only** (no flat singles), prefers booking-code dry-runs, and never automates login or stores SportyBet passwords/OTPs.

Tournament URL (default):

`https://www.sportybet.com/ng/sport/tableTennis/sr:category:88/sr:tournament:36377/`

---

## What it does

1. Reuses a **persistent Chromium profile** so you sign into SportyBet **once** manually (`--login`).
2. Scrapes upcoming TT Elite matches, filters odds, verifies H2H/form, applies same-day session learning (SQLite).
3. Builds one or more **independent accas** (zero shared legs) when clean legs reach **3.00+** (prefer **4.00+**).
4. **Default `MODE=dry_run`:** clears slip → adds legs → **Book a Bet** → captures the free **6-char Booking Code** → clears slip → **places zero money**.
5. Sends a Telegram alert with **Booking Code + exact 10% NGN stake** at the top (silent on PASS by default).
6. Live auto-place only when **`MODE=live` and `--confirm-live`**, with odds-drift abort and hard risk guardrails.

---

## Windows setup (step-by-step)

### 1. Prerequisites

- Windows 10/11
- [Python 3.11+](https://www.python.org/downloads/) (tick **Add python.exe to PATH**)
- Git (optional)

### 2. Clone & virtualenv

```bat
git clone https://github.com/Jbgabreal/tt-elite-sportybet-bot.git
cd tt-elite-sportybet-bot

python -m venv .venv
.venv\Scripts\activate

python -m pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium
```

### 3. Configure secrets (local only)

```bat
copy .env.example .env
notepad .env
```

Set at least:

```env
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_CHAT_ID=your_chat_id
MODE=dry_run
```

`.env` is gitignored. **Never** put SportyBet passwords in `.env`.

### 4. One-time manual login (required)

```bat
python -m tt_elite_bot --login
```

A visible Chromium window opens. Sign into SportyBet Nigeria yourself (including any OTP/captcha). When the balance appears, the session is saved under `.browser_profile/`. Close when prompted / after success.

If you are later signed out or hit a captcha/OTP wall, the bot **aborts cleanly** and sends a Telegram alert. Re-run `--login`.

### 5. Dry-run test (Booking Code mode)

```bat
python -m tt_elite_bot --once --headed
```

Or loop every 30 minutes:

```bat
python -m tt_elite_bot --loop --interval-minutes 30 --headed
```

Expected dry-run behavior:

- Remove All on betslip
- Add clean acca legs
- Click **Book a Bet**
- Capture 6-char code
- Telegram: code + ₦ stake first
- Remove All again
- **No real money placed**

### 6. Live auto-place (explicit opt-in)

Only when you intentionally want real stakes:

1. Set `MODE=live` in `.env`
2. Pass **`--confirm-live`**

```bat
python -m tt_elite_bot --once --headed --confirm-live
```

Without `--confirm-live`, even `MODE=live` stays on booking-code dry-run.

Pre-confirm, the bot re-reads slip legs/odds/total/stake and **aborts** if any leg ≤ 1.35, total &lt; 3.00, stake mismatches, or unexpected legs appear.

---

## Risk guardrails

| Guardrail | Default | Behavior |
|-----------|---------|----------|
| Execution mode | `dry_run` | Booking codes only unless `live` + `--confirm-live` |
| Stake | 10% of **current** available NGN | Even if earlier tickets are still running |
| Ceiling / floor | `MAX_STAKE_NGN=50000` / `MIN_STAKE_NGN=100` | Hard cap & floor |
| 5R kill switch | `MAX_CONSECUTIVE_LOSSES=5` | Halt + Telegram; resume with `--reset-kill-switch` |
| Daily caps | `MAX_DAILY_BETS` / `MAX_DAILY_LOSS_NGN` | Circuit breakers |
| Duplicate lock | SQLite by match IDs / player pairs + start | Never double-bet same window |
| Odds filters | Ban ≤ 1.35; sweet spot 1.45–2.15 | Configurable |
| Accas only | Min total 3.00; prefer 4.00+ | PASS if &lt; 2 clean legs or combined &lt; 3.00 |
| Multi-acca | Zero shared legs | Split 10% risk (e.g. 5%/5%) |

Settle results (updates 5R streak):

```bat
python -m tt_elite_bot --settle-ticket TICKET_UUID loss
python -m tt_elite_bot --reset-kill-switch
```

Record a scoreline for same-day 0-3 sweep learning:

```bat
python -m tt_elite_bot --record-scoreline MATCH_ID "Player A" "Player B" "Player B" 0 3
```

---

## Strategy notes

- **H2H primary:** `https://ogtabletennis.com/matches/{surname-first}-vs-{surname-first}` (swap order if empty)
- **H2H secondary:** `https://www.aiscore.com/head-to-head/table-tennis/{a}-vs-{b}`
- **Auto-PASS** (still eligible as a clean leg) on 0-match / 1-match H2H or unverifiable matchups
- Prioritizes same-day session form and recent H2H (last 5–15) over stale all-time
- SQLite ledger flags players swept **0-3** earlier in the session and tracks hot/cold opponents

---

## CLI reference

```bat
python -m tt_elite_bot --login
python -m tt_elite_bot --once [--headed]
python -m tt_elite_bot --loop --interval-minutes 30 [--headed]
python -m tt_elite_bot --inspect-selectors [--headed]
python -m tt_elite_bot --confirm-live   REM only with MODE=live
python -m tt_elite_bot --reset-kill-switch
python -m tt_elite_bot -v --once
```

Entry points: `python -m tt_elite_bot` or `tt-elite-bot` (after `pip install -e .`).

Screenshots land in `artifacts/`. SQLite DB defaults to `data/tt_elite.db`.

---

## Tests

```bat
.venv\Scripts\activate
pip install -r requirements.txt
pytest
```

Coverage includes odds bans, sweet-spot, acca builder edge cases (4.00+, 3.00–3.99, PASS &lt; 3.00, multi-acca zero shared legs), H2H auto-PASS, 5R kill switch, duplicate lock, stake ceiling/floor, odds-drift abort, and 0-3 sweep learning.

---

## Project layout

```
tt_elite_bot/
  cli.py              CLI
  runner.py           Orchestration loop
  config.py           pydantic-settings
  strategy.py         Filters + acca builder
  h2h.py              ogtabletennis / aiscore
  ledger.py           SQLite tickets, locks, session flags
  guardrails.py       Mode, stake, 5R, drift, caps
  sportybet_driver.py Playwright page object
  selectors.py        Tunable DOM selectors
  notifier.py         Telegram Bot API
tests/                pytest suite
.env.example          Secret/config template
```

---

## Safety / disclaimer

This tool is for personal desktop automation research. Gambling involves risk of loss. You are solely responsible for compliance with SportyBet terms, local law, and your own bankroll rules. The authors place **no** bets on your behalf; live mode is an explicit local opt-in.
