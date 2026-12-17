# TT Elite SportyBet Bot

Standalone **Python 3.11+ / Playwright** desktop automation for SportyBet Nigeria table tennis. It builds **clean singles + accumulators**, prefers booking-code dry-runs, and never automates login or stores SportyBet passwords/OTPs.

Default tournaments (configurable via `TOURNAMENT_IDS`):

- **36377** — TT Elite Series
- **32129** — International TT Cup

Each tournament listing is scraped separately so legs/tickets are tagged with `tournament_id` / `tournament_name` (mixed accas tagged `mixed`).

---

## What it does

1. Reuses a **persistent Chromium profile** so you sign into SportyBet **once** manually (`--login` or the local web dashboard).
2. Scrapes upcoming TT Elite matches, filters odds, verifies H2H/form, applies same-day session learning (SQLite).
3. Builds one or more **independent accas** (zero shared legs) when clean legs reach **3.00+**, **preferring clean 2-folds** over stretching to a 3rd coin-flip leg just to chase **4.00–5.00+**.
4. **Default `MODE=dry_run`:** clears slip → adds legs → **Book a Bet** → captures the free **6-char Booking Code** → clears slip → **places zero money**.
5. Sends a Telegram alert with **Booking Code + exact NGN stake** at the top (silent on PASS by default). Also alerts **new clean legs** even on PASS (deduped per session in SQLite).
6. Live auto-place only when **`MODE=live` and `--confirm-live`** (CLI) or **explicit Live Auto-Place confirmation** in the web UI, with odds-drift abort and hard risk guardrails.
7. Optional **local web dashboard** at `http://127.0.0.1:8000` (Python/FastAPI only — no Node build). While the dashboard runs, Telegram **long-poll commands** (`/scan`, `/status`, `/help`) work from your configured chat (no webhooks).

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
TELEGRAM_CLEAN_LEG_ALERTS=true
TELEGRAM_COMMANDS_ENABLED=true
MODE=dry_run
```

`.env` is gitignored. **Never** put SportyBet passwords in `.env`.

### 4. One-time manual login (required)

```bat
python -m tt_elite_bot --login
```

A visible Chromium window opens. Sign into SportyBet Nigeria yourself (including any OTP/captcha). When the balance appears, the session is saved under `.browser_profile/`. Close when prompted / after success.

If you are later signed out or hit a captcha/OTP wall, the bot **aborts cleanly** and sends a Telegram alert. Re-run `--login`.

### 5. Local web dashboard (recommended for Bukola)

Python-only — no Node/npm. With `.venv` already set up:

```bat
start-dashboard.bat
```

Or:

```bat
.venv\Scripts\python.exe -m tt_elite_bot --web
```

- Opens **`http://127.0.0.1:8000`** (bound to localhost only by default).
- Use **Open SportyBet Login** for headed Chromium sign-in (OTP/captcha OK). The dashboard never asks for or stores a SportyBet password.
- **Scan Now** builds qualifying acca cards with booking codes, legs, H2H/form notes, and exact NGN stakes (default 2.5% of available balance).
- **Place Bet** always shows a confirmation modal; Dry-Run / Booking Code Only is the default.
- Switching to **Live Auto-Place** requires typing `ENABLE LIVE AUTO-PLACE` and checking the safety box.
- Auto-scan interval, stake %, and strategy toggles persist in local SQLite.
- Pass `--no-browser` to skip auto-opening a tab; override bind with `--host` / `--port` if needed (keep `127.0.0.1` for local security).

#### Telegram remote commands (dashboard must be running)

With `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` set and `TELEGRAM_COMMANDS_ENABLED=true` (default), the dashboard long-polls Telegram `getUpdates` (offset persisted in SQLite — no webhooks).

| Command | Action |
|---------|--------|
| `/scan` | Same as **Scan Now** (same `start_scan` path / Live Auto-Place rules). Replies `Scan started`, then a result summary. `Scan already running` if busy. Rate-limited to 1 / 60s. |
| `/status` | Balance, mode, Auto-Scan, Live Auto-Place, open bets, last scan |
| `/help` | List commands |

Only messages from `TELEGRAM_CHAT_ID` are accepted; other chats are ignored. There are **no** Telegram commands that change settings or place/cancel bets.

### 6. Dry-run test (Booking Code mode, CLI)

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

### 7. Live auto-place (explicit opt-in)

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
| Stake | 2.5% of **current** available NGN (configurable) | Even if earlier tickets are still running |
| Ceiling / floor | `MAX_STAKE_NGN=50000` / `MIN_STAKE_NGN=100` | Hard cap & floor |
| 5R kill switch | `MAX_CONSECUTIVE_LOSSES=5` | Halt + Telegram in **live** only; dry-run tracks streak/warning; resume with `--reset-kill-switch` |
| Daily caps | `MAX_DAILY_BETS` / `MAX_DAILY_LOSS_NGN` | Circuit breakers |
| Duplicate lock | SQLite by match IDs / player pairs + start | Never double-bet same window |
| Odds filters | Ban ≤ 1.35; continuous 1.45–1.99 (hard 2.00+ cap); negative-drift ≥ +0.08 | Configurable |
| Same-day form | Veto first-match 0-0 + net ≤ -2; soft prefer net ≥ +2; keep same-day H2H loss veto | Configurable |
| Accas only | Min total 3.00; prefer clean 2-folds | PASS if &lt; 2 clean legs or combined &lt; 3.00 |
| Multi-acca | Zero shared legs | Split stake risk across tickets |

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

## Strategy notes (2026-12-12)

- **H2H primary:** `https://ogtabletennis.com/matches/{surname-first}-vs-{surname-first}` (swap order if empty)
- **H2H secondary:** `https://www.aiscore.com/head-to-head/table-tennis/{a}-vs-{b}`
- **Auto-PASS** (still eligible as a clean leg) on 0-match / 1-match H2H or unverifiable matchups
- Weight **real recent H2H separation** heavily: **~65%+** across **≥4–5** meetings; near **50/50 coin flips** are watch-listed and must not stretch a 2-fold into a 3-fold
- **Prefer clean 2-folds (3.00+)** over padding a 3rd coin-flip leg just to hit 4.00–5.00+
- Same-day form is a **veto** (0–3 sweeps / collapses) — **do not chase** 1–2 match same-day win streaks
- SQLite ledger flags players swept **0-3** earlier in the session and tracks hot/cold opponents for the watch list

---

## CLI reference

```bat
python -m tt_elite_bot --web [--host 127.0.0.1] [--port 8000] [--no-browser]
python -m tt_elite_bot --login
python -m tt_elite_bot --once [--headed]
python -m tt_elite_bot --loop --interval-minutes 30 [--headed]
python -m tt_elite_bot --inspect-selectors [--headed]
python -m tt_elite_bot --confirm-live   REM only with MODE=live
python -m tt_elite_bot --reset-kill-switch
python -m tt_elite_bot -v --once
python -m tt_elite_bot.auditor_token
```

Windows helper: `start-dashboard.bat` → `.venv\Scripts\python.exe -m tt_elite_bot --web`.

Entry points: `python -m tt_elite_bot` or `tt-elite-bot` (after `pip install -e .`).

Screenshots land in `artifacts/`. SQLite DB defaults to `data/tt_elite.db`.

### Auditor token (scheduled settle on Windows)

After `#49` auth, `POST /api/outcomes/settle` needs a bearer. Mint a **5-minute,
single-use** auditor JWT (owner reads + settle only) with the engine HMAC keys.
Full allowlist and security notes: `docs/AUTH_ADMIN.md` / `docs/architecture/API_CONTRACT.md`.

**Mint one token per HTTP call** (`jti` cannot be reused). Do **not** redirect
the token to a temp file. Run from the **repo folder** (`.env` / `data/` are
cwd-relative). In a `.bat` use `%%A`; at an interactive `cmd.exe` prompt use
`%A`; from PowerShell use `cmd /c "..."`.

Settle (`.bat`):

```bat
cd /d C:\path\to\tt-elite-sportybet-bot
for /f "usebackq delims=" %%A in (`".venv\Scripts\python.exe" -m tt_elite_bot.auditor_token`) do @curl.exe -sS -X POST "http://127.0.0.1:8000/api/outcomes/settle" -H "Authorization: Bearer %%A"
```

GET read (`.bat`):

```bat
cd /d C:\path\to\tt-elite-sportybet-bot
for /f "usebackq delims=" %%A in (`".venv\Scripts\python.exe" -m tt_elite_bot.auditor_token`) do @curl.exe -sS "http://127.0.0.1:8000/api/status" -H "Authorization: Bearer %%A"
```

Requires `WAGERLY_JWT_KEYS` or `.tt_elite_secrets.json` (`jwt_keys`) next to the DB.

### Remote tunnel (ngrok) hardening

If Wagerly reaches this PC through ngrok (or any reverse proxy), keep
`--host 127.0.0.1`. Tunnelled requests are classified as **remote**: no owner
HTML token inject, no localhost owner GET fallback, no opaque owner bearer, no
auditor JWT — only Wagerly customer/admin JWTs on the remote path allowlist
(default includes `GET /api/lifecycle`, `POST /api/lifecycle/pause`, admin
lifecycle/reviews/activate/pause, plus status/summary/history/activity). Full
details: `docs/AUTH_ADMIN.md`. Sample edge policy:
`docs/examples/ngrok-traffic-policy.yml`.

```bat
ngrok http --url=YOUR_STATIC_DOMAIN.ngrok-free.app 127.0.0.1:8000 --traffic-policy-file=docs/examples/ngrok-traffic-policy.yml
```

---

## Tests

```bat
.venv\Scripts\activate
pip install -r requirements.txt
pytest
```

Coverage includes odds bans, continuous 1.45–1.99 band (hard 2.00+ cap), negative-drift veto, live-odds re-validation at booking/placement, same-day first-match / cold-net vetoes + hot-net ranking, same-day H2H loss + extended last-15 floor, SQLite scan-leg / ticket / outcome logging, acca builder edge cases (prefer 2-folds, 3.00+, multi-acca zero shared legs), H2H auto-PASS / strong separation / coin-flip watch list, prefer-2-fold policy, 5R kill switch (live-only enforcement), duplicate lock, 2.5% stake default + ceiling/floor, odds-drift abort, 0-3 sweep learning, and FastAPI dashboard routes (dry-run default, live-mode dual confirmation, kill-switch placement block, leg-stats summary, no Telegram token leakage).

---

## Project layout

```
tt_elite_bot/
  cli.py              CLI (--web dashboard launcher)
  auditor_token.py    Mint single-use auditor JWT (stdout)
  runner.py           Orchestration loop
  config.py           pydantic-settings
  strategy.py         Filters + acca builder
  h2h.py              ogtabletennis / aiscore
  ledger.py           SQLite tickets, locks, session flags, dashboard settings
  guardrails.py       Mode, stake, 5R, drift, caps
  sportybet_driver.py Playwright page object
  selectors.py        Tunable DOM selectors
  notifier.py         Telegram Bot API (booking + clean-leg alerts)
  telegram_commands.py  Dashboard long-poll /scan /status /help
  web/                FastAPI local dashboard (templates + static)
tests/                pytest suite
start-dashboard.bat   Windows one-click dashboard
.env.example          Secret/config template
```

---

## Safety / disclaimer

This tool is for personal desktop automation research. Gambling involves risk of loss. You are solely responsible for compliance with SportyBet terms, local law, and your own bankroll rules. The authors place **no** bets on your behalf; live mode is an explicit local opt-in.
