(() => {
  const $ = (id) => document.getElementById(id);

  let pendingPlaceId = null;
  let pollTimer = null;
  let statusTimer = null;
  /** Last scan.finished_at seen from /api/status — used to refresh data only on change. */
  let lastScanFinishedAt = null;
  let lastScanRunning = false;
  /** True when the user has edited settings inputs since the last apply/save. */
  let settingsDirty = false;
  /** Defer scan-result re-render while Place Bet modal is open. */
  let deferredScanRefresh = false;
  let dataRefreshInFlight = false;
  /** Short SITE_TIMEZONE label from /api/status (EST / EDT). */
  let siteTzAbbr = "EST";

  const SETTINGS_FIELD_IDS = [
    "auto-scan",
    "auto-interval",
    "execution-mode",
    "strategy-profile",
    "delta-base-target",
    "stake-pct",
    "min-acca-odds",
    "max-daily-bets",
    "daily-profit-target-pct",
    "daily-profit-target-ngn",
    "place-clean-singles",
    "place-accas",
    "prefer-two-folds",
    "skip-open-bets",
    "chase-streaks",
    "loss-streak-override",
    "sync-loss-streak",
    "live-phrase",
    "live-checkbox",
    "telegram-clean-legs",
    "customer-login-browser",
    "telegram-forward-chats",
    "tournament-ids",
  ];

  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("on");
    setTimeout(() => el.classList.remove("on"), 3200);
  }

  function naira(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    return `₦${Number(v).toLocaleString("en-NG", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function badgeForSession(status) {
    if (status === "Signed In") return "ok";
    if (status === "Signed Out") return "danger";
    return "muted";
  }

  function authHeaders() {
    const headers = { "Content-Type": "application/json" };
    const tokEl = document.querySelector('meta[name="tt-elite-token"]');
    const custEl = document.querySelector('meta[name="tt-elite-customer"]');
    const token = tokEl && tokEl.getAttribute("content");
    const customer = custEl && custEl.getAttribute("content");
    if (token) headers["Authorization"] = `Bearer ${token}`;
    if (customer) headers["X-TT-Elite-Customer"] = customer;
    return headers;
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { ...authHeaders(), ...(opts.headers || {}) },
      ...opts,
    });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
    if (!res.ok) {
      const detail = (data && (data.detail || data.message)) || res.statusText;
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    return data;
  }

  function renderAccas(accas) {
    const root = $("acca-list");
    if (!accas || !accas.length) {
      root.innerHTML = `<div class="empty">No qualifying singles/accas yet. Run Scan Now.</div>`;
      return;
    }
    root.innerHTML = accas.map((a) => {
      const code = a.booking_code || "————";
      const betType = (a.bet_type || (a.legs && a.legs.length === 1 ? "single" : "acca")).toUpperCase();
      const legs = a.legs.map((leg) => `
        <li>
          <div>
            <strong>${escapeHtml(leg.selection)}</strong> ${fadeColdOppBadge(leg)}
            <div class="meta">${escapeHtml(leg.player_a)} vs ${escapeHtml(leg.player_b)} · ${escapeHtml(leg.start_time || "TBD")}</div>
          </div>
          <div class="meta">@ ${Number(leg.odds).toFixed(2)}</div>
          <div class="note">${escapeHtml(leg.h2h_note || "")}${leg.form_note ? " · " + escapeHtml(leg.form_note) : ""}</div>
        </li>
      `).join("");
      return `
        <article class="acca-card" data-id="${escapeHtml(a.id)}">
          <div class="acca-head">
            <div>
              <div class="code"><span class="badge muted">${escapeHtml(betType)}</span> ${escapeHtml(code)}</div>
              <div class="meta">${escapeHtml(a.label)} · odds ${Number(a.total_odds).toFixed(2)} · stake ${naira(a.stake_ngn)}</div>
            </div>
            <div class="actions">
              <button class="secondary btn-copy" type="button" data-code="${escapeHtml(code)}">Copy</button>
              <button class="primary btn-place" type="button" data-id="${escapeHtml(a.id)}">Place Bet</button>
            </div>
          </div>
          <ul class="legs">${legs}</ul>
        </article>
      `;
    }).join("");

    root.querySelectorAll(".btn-copy").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const code = btn.getAttribute("data-code") || "";
        try {
          await navigator.clipboard.writeText(code);
          toast(`Copied ${code}`);
        } catch {
          toast("Copy failed");
        }
      });
    });
    root.querySelectorAll(".btn-place").forEach((btn) => {
      btn.addEventListener("click", () => openPlaceModal(btn.getAttribute("data-id"), accas));
    });
  }

  function h2hSummary(leg) {
    const meetings = Number(leg.h2h_meetings || 0);
    if (leg.h2h_win_rate !== null && leg.h2h_win_rate !== undefined && meetings > 0) {
      const pct = Math.round(Number(leg.h2h_win_rate) * 100);
      return `${pct}% over ${meetings}`;
    }
    return leg.h2h_note || "H2H n/a";
  }

  function fadeColdOppBadge(leg) {
    if (!leg || !leg.fade_cold_opp) return "";
    const ow = leg.opp_same_day_wins;
    const ol = leg.opp_same_day_losses;
    const on = leg.opp_same_day_net;
    let detail = "";
    if (ow !== null && ow !== undefined && ol !== null && ol !== undefined) {
      const netTxt = (on !== null && on !== undefined)
        ? ` / net ${Number(on) >= 0 ? "+" : ""}${on}`
        : "";
      detail = ` ${ow}W-${ol}L${netTxt}`;
    }
    return `<span class="badge warn" title="Fade cold opponent">Fade Cold Opp${escapeHtml(detail)}</span>`;
  }

  function cleanOutsideSweetSpotBadge(item) {
    if (!item || !item.clean_outside_sweet_spot) return "";
    return `<span class="badge ok" title="Passes H2H, same-day form, and drift — still rejected for odds band (not bettable)">Clean (outside sweet spot)</span>`;
  }

  function rejectedForensicHint(item) {
    if (!item) return "";
    const parts = [];
    if (item.clean_outside_sweet_spot) {
      const summary = h2hSummary(item);
      if (summary && summary !== "H2H n/a") parts.push(summary);
      if (item.form_note) parts.push(item.form_note);
    } else if (item.non_odds_reason) {
      parts.push(item.non_odds_reason);
      if (item.form_note && item.form_note !== item.non_odds_reason) {
        parts.push(item.form_note);
      }
    } else {
      const summary = h2hSummary(item);
      if (item.h2h_note || (item.h2h_meetings && Number(item.h2h_meetings) > 0)) {
        if (summary && summary !== "H2H n/a") parts.push(summary);
      }
      if (item.form_note) parts.push(item.form_note);
    }
    if (!parts.length) return "";
    return `<div class="hint">${escapeHtml(parts.join(" · "))}</div>`;
  }

  function renderCleanLegs(legs) {
    const root = $("clean-legs");
    if (!root) return;
    if (!legs || !legs.length) {
      root.innerHTML = `<div class="empty">No clean legs this window.</div>`;
      return;
    }
    const countLabel = legs.length === 1 ? "1 clean leg" : `${legs.length} clean legs`;
    root.innerHTML = `
      <div class="hint" style="margin-bottom:0.5rem">${escapeHtml(countLabel)}</div>
      ${legs.map((leg) => `
        <div class="watch-card">
          <strong>${escapeHtml(leg.selection)}</strong> ${fadeColdOppBadge(leg)}
          <div class="meta">${escapeHtml(leg.player_a)} vs ${escapeHtml(leg.player_b)} @ ${Number(leg.odds).toFixed(2)}</div>
          <div class="hint">${escapeHtml(h2hSummary(leg))}${leg.form_note ? " · " + escapeHtml(leg.form_note) : ""}</div>
        </div>
      `).join("")}
    `;
  }

  function renderWatch(items) {
    const root = $("watch-list");
    if (!items || !items.length) {
      root.innerHTML = `<div class="empty">Watch list empty.</div>`;
      return;
    }
    root.innerHTML = items.map((w) => `
      <div class="watch-card">
        <strong>${escapeHtml(w.selection)}</strong>
        <div class="meta">${escapeHtml(w.player_a)} vs ${escapeHtml(w.player_b)} @ ${Number(w.odds).toFixed(2)}${w.start_time ? ` · ${escapeHtml(w.start_time)}` : ""}</div>
        <div class="hint">${escapeHtml(w.reason)}</div>
      </div>
    `).join("");
  }

  function renderRejected(items) {
    const root = $("rejected-list");
    if (!root) return;
    if (!items || !items.length) {
      root.innerHTML = `<div class="empty">No rejected sides this window.</div>`;
      return;
    }
    root.innerHTML = items.map((r) => `
      <div class="watch-card">
        <strong>${escapeHtml(r.selection || "")}</strong> ${cleanOutsideSweetSpotBadge(r)} ${fadeColdOppBadge(r)}
        <div class="meta">${escapeHtml(r.match || "")}${r.odds ? ` · odds ${escapeHtml(String(r.odds))}` : ""}</div>
        <div class="hint">${escapeHtml(r.reason || "")}</div>
        ${rejectedForensicHint(r)}
      </div>
    `).join("");
  }

  function openPlaceModal(id, accas) {
    const acca = (accas || []).find((a) => a.id === id);
    if (!acca) return;
    pendingPlaceId = id;
    const mode = $("execution-mode").value;
    $("place-mode-note").textContent = mode === "live"
      ? "LIVE AUTO-PLACE is enabled — confirming will attempt a real-money placement through Playwright (5R halt + odds guards apply)."
      : "Dry-Run mode — confirming captures a booking code only (zero money placed). 5R halt is tracked but not enforced until live.";
    $("place-summary").innerHTML = `
      <div class="stat-row" style="grid-template-columns:1fr 1fr">
        <div class="stat"><span class="label">Odds</span><span class="value">${Number(acca.total_odds).toFixed(2)}</span></div>
        <div class="stat"><span class="label">Stake</span><span class="value">${naira(acca.stake_ngn)}</span></div>
      </div>
      <ul class="legs">${acca.legs.map((leg) => `
        <li>
          <div><strong>${escapeHtml(leg.selection)}</strong><div class="meta">${escapeHtml(leg.player_a)} vs ${escapeHtml(leg.player_b)}</div></div>
          <div>@ ${Number(leg.odds).toFixed(2)}</div>
        </li>`).join("")}</ul>
    `;
    $("place-modal").classList.add("on");
  }

  function closePlaceModal() {
    pendingPlaceId = null;
    $("place-modal").classList.remove("on");
    if (deferredScanRefresh) {
      deferredScanRefresh = false;
      refreshScanResult().catch((err) => toast(err.message));
    }
  }

  function isPlaceModalOpen() {
    return $("place-modal").classList.contains("on");
  }

  function markSettingsDirty() {
    settingsDirty = true;
  }

  function wireSettingsDirtyTracking() {
    SETTINGS_FIELD_IDS.forEach((id) => {
      const el = $(id);
      if (!el) return;
      const evt = el.tagName === "SELECT" || el.type === "checkbox" ? "change" : "input";
      el.addEventListener(evt, markSettingsDirty);
    });
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function applySettings(settings) {
    if (settingsDirty) return;
    if ($("customer-login-browser")) $("customer-login-browser").value = settings.customer_login_headed === false ? "headless" : "headed";
    $("auto-scan").checked = !!settings.auto_scan_enabled;
    $("auto-interval").value = settings.auto_scan_interval_minutes;
    $("execution-mode").value = settings.execution_mode;
    if ($("strategy-profile")) $("strategy-profile").value = settings.strategy_profile || "alpha";
    renderDeltaRecovery(settings.delta_recovery, settings.strategy_profile);
    $("live-confirm-box").classList.toggle("on", settings.execution_mode === "live" && !settings.live_confirmed);
    $("stake-pct").value = settings.strategy.stake_pct;
    if ($("min-acca-odds")) {
      $("min-acca-odds").value = settings.strategy.min_acca_odds ?? 2.0;
    }
    if ($("max-daily-bets")) {
      $("max-daily-bets").value = settings.strategy.max_daily_bets ?? 0;
    }
    if ($("daily-profit-target-pct")) {
      const pct = Number(settings.strategy.daily_profit_target_pct || 0);
      $("daily-profit-target-pct").value = pct > 0 ? (pct * 100) : 0;
    }
    if ($("daily-profit-target-ngn")) {
      $("daily-profit-target-ngn").value = settings.strategy.daily_profit_target_ngn ?? 0;
    }
    if ($("tournament-ids")) {
      const tids = settings.strategy.tournament_ids;
      $("tournament-ids").value = Array.isArray(tids) && tids.length
        ? tids.join(",")
        : "36377,32129";
    }
    if ($("place-clean-singles")) {
      $("place-clean-singles").checked = settings.strategy.place_clean_singles !== false;
    }
    if ($("place-accas")) {
      $("place-accas").checked = settings.place_accas !== false;
    }
    $("prefer-two-folds").checked = !!settings.strategy.prefer_two_folds;
    if ($("skip-open-bets")) {
      $("skip-open-bets").checked = settings.strategy.skip_legs_in_open_bets !== false;
    }
    $("chase-streaks").checked = !!settings.strategy.chase_same_day_streaks;
    if ($("telegram-clean-legs")) {
      $("telegram-clean-legs").checked = settings.telegram_clean_leg_alerts !== false;
    }
    if ($("telegram-forward-chats")) {
      $("telegram-forward-chats").value = settings.telegram_forward_chat_ids || "";
    }
  }

  function renderBlocklist(status) {
    const root = $("leg-blocklist");
    const pauseNote = $("auto-place-pause-note");
    if (pauseNote) {
      if (status.auto_place_paused) {
        pauseNote.textContent = `Auto-place paused: ${status.auto_place_pause_reason || "infrastructure backoff"}`;
      } else {
        pauseNote.textContent = "";
      }
    }
    if (!root) return;
    const items = status.leg_blocklist || [];
    if (!items.length) {
      root.innerHTML = `<div class="empty">No active blocklist entries this session.</div>`;
      return;
    }
    root.innerHTML = items.map((b) => `
      <div class="watch-card">
        <strong>${escapeHtml(b.match_key)}</strong>
        <div class="meta">${escapeHtml(b.source)} · ${escapeHtml(formatSiteClock(b.created_at) || b.created_at || "")}</div>
        <div class="hint">${escapeHtml(b.reason || "")}${b.expires_at ? ` · expires ${escapeHtml(formatSiteClock(b.expires_at) || b.expires_at)}` : ""}</div>
      </div>
    `).join("");
  }

  function renderDailyCaps(caps) {
    const root = $("daily-caps-row");
    if (!root) return;
    const day = caps.day || "—";
    const bets = caps.bets_count ?? 0;
    const maxBets = caps.max_daily_bets ?? 0;
    const betsLabel = caps.bets_unlimited || maxBets <= 0
      ? `${bets} bets today (unlimited)`
      : `${bets} / ${maxBets} bets today`;
    const sod = caps.start_of_day_balance_ngn;
    const profit = caps.day_profit_ngn;
    const target = caps.effective_profit_target_ngn;
    const pct = Number(caps.daily_profit_target_pct || 0);
    const ngnTarget = Number(caps.daily_profit_target_ngn || 0);
    const targetOn = pct > 0 || ngnTarget > 0;
    let profitBadge = `<span class="badge muted">SoD ${naira(sod)}</span>`;
    if (sod != null && profit != null) {
      profitBadge += `<span class="badge ${profit >= 0 ? "ok" : "danger"}">Day P&amp;L ${naira(profit)}</span>`;
    } else {
      profitBadge += `<span class="badge muted">Day P&amp;L —</span>`;
    }
    if (targetOn) {
      const reached = !!caps.profit_target_reached;
      profitBadge += `<span class="badge ${reached ? "ok" : "muted"}">Target ${naira(target)}${reached ? " reached" : ""}</span>`;
    } else {
      profitBadge += `<span class="badge muted">Profit target off</span>`;
    }
    if (caps.sportybet_daily_limit_hit) {
      profitBadge += `<span class="badge danger">SportyBet daily limit</span>`;
    }
    root.innerHTML = `
      <span class="badge muted">${escapeHtml(day)}</span>
      <span class="badge muted">${escapeHtml(betsLabel)}</span>
      ${profitBadge}
    `;
  }

  function renderDeltaRecovery(delta, profile) {
    const box = $("delta-recovery-box");
    const isDelta = (profile || "") === "delta";
    const show =
      isDelta ||
      (delta && (Number(delta.step) > 1 || Number(delta.cycle_lost_ngn) > 0));
    if (box) box.style.display = show ? "block" : "none";
    // Delta ignores % of balance — hide stake % and show a short hint instead.
    if ($("stake-pct-field")) {
      $("stake-pct-field").style.display = isDelta ? "none" : "";
    }
    if ($("stake-pct-delta-hint")) {
      $("stake-pct-delta-hint").style.display = isDelta ? "block" : "none";
    }
    if (!delta && !isDelta) return;
    const step = delta ? (delta.step ?? 1) : 1;
    const lost = delta ? Math.round(Number(delta.cycle_lost_ngn || 0)) : 0;
    const base = delta ? Math.round(Number(delta.base_target_ngn || 2500)) : 2500;
    if ($("delta-step")) $("delta-step").textContent = String(step);
    if ($("delta-lost")) $("delta-lost").textContent = String(lost);
    // Editable base: do not clobber while the operator is typing.
    if ($("delta-base-target") && !settingsDirty) {
      $("delta-base-target").value = String(base);
    }
  }

  /** Prefer the dropdown while the operator has unsaved profile edits. */
  function strategyProfileForUi(serverProfile) {
    if (settingsDirty && $("strategy-profile")) {
      return $("strategy-profile").value || serverProfile || "";
    }
    return serverProfile || ($("strategy-profile") && $("strategy-profile").value) || "";
  }

  /**
   * Update status chrome (session, kill switch, scan badge, countdown).
   * Settings form sync is opt-in so the 5s poll does not clobber unsaved edits.
   */
  function renderStatus(status, { syncSettings = false } = {}) {
    const sess = status.session;
    $("session-status").innerHTML = `<span class="badge ${badgeForSession(sess.status)}">${escapeHtml(sess.status)}</span>`;
    $("session-balance").textContent = naira(sess.balance_ngn ?? status.balance_ngn);
    $("session-stake").textContent = naira(sess.next_stake_ngn ?? status.next_stake_ngn);
    $("session-detail").textContent = sess.detail || "";
    renderDeltaRecovery(
      status.delta_recovery || (status.settings && status.settings.delta_recovery),
      strategyProfileForUi(
        (status.settings && status.settings.strategy_profile) || ""
      )
    );

    const ks = status.kill_switch;
    const ksState = ks.active && ks.enforced
      ? " — HALT (live)"
      : ks.active
        ? " — ACTIVE (warning; live-only halt)"
        : ks.enforced
          ? " — live policy on"
          : "";
    $("streak-label").textContent = `Streak ${ks.streak} / ${ks.max_streak}${ksState}`;
    $("streak-label").style.color = ks.active ? "var(--danger)" : "var(--muted)";
    if ($("streak-note")) {
      $("streak-note").textContent = ks.note
        || "5R halt is enforced in live automated mode only; dry-run still tracks the streak.";
    }

    $("telegram-status").textContent = status.telegram.configured
      ? "Telegram: configured (token never shown)"
      : "Telegram: not configured — set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID in .env";

    if (syncSettings) {
      applySettings(status.settings);
    }
    renderBlocklist(status);
    renderDailyCaps(status.daily_caps || {});

    const scan = status.scan;
    $("scan-badge").textContent = scan.phase || "idle";
    $("scan-badge").className = `badge ${scan.running ? "warn" : "muted"}`;
    $("scan-message").textContent = scan.message || "Ready";
    $("scan-spinner").classList.toggle("on", !!scan.running);
    $("btn-scan").disabled = !!scan.running;

    if (status.site_timezone_abbr) {
      siteTzAbbr = status.site_timezone_abbr;
    }
    if (status.auto_scan_next_at && status.settings.auto_scan_enabled) {
      const next = new Date(status.auto_scan_next_at);
      const secs = Math.max(0, Math.round((next - Date.now()) / 1000));
      const m = Math.floor(secs / 60);
      const s = secs % 60;
      const clock = formatSiteClock(status.auto_scan_next_at);
      $("auto-countdown").textContent = clock
        ? `Next run in ${m}m ${String(s).padStart(2, "0")}s · ${clock}`
        : `Next run in ${m}m ${String(s).padStart(2, "0")}s`;
    } else {
      $("auto-countdown").textContent = status.settings.auto_scan_enabled ? "Scheduling…" : "Auto-scan off";
    }

    if (scan.pass_reason) {
      $("pass-box").textContent = `PASS window: ${scan.pass_reason}`;
    }
  }

  /**
   * Lightweight data refresh after a background (or other-tab) scan finishes.
   * Skips /api/status settings form overwrite; defers scan lists if Place Bet is open.
   */
  async function refreshDataAfterScan() {
    if (dataRefreshInFlight) return;
    dataRefreshInFlight = true;
    try {
      const history = await api("/api/history");
      renderHistory(history);
      if (isPlaceModalOpen()) {
        deferredScanRefresh = true;
      } else {
        await refreshScanResult();
      }
    } finally {
      dataRefreshInFlight = false;
    }
  }

  /**
   * Detect scan completion via finished_at / running edge without fetching
   * /api/scan/result or /api/history on every status tick.
   */
  function noteScanStateFromStatus(status) {
    const scan = status.scan || {};
    const finishedAt = scan.finished_at || null;
    const running = !!scan.running;
    const finishedChanged = Boolean(finishedAt && finishedAt !== lastScanFinishedAt);
    const justFinished = lastScanRunning && !running;
    lastScanFinishedAt = finishedAt;
    lastScanRunning = running;
    // Manual Scan Now uses pollScanWhileRunning → refreshAll; avoid a duplicate fetch.
    if (pollTimer) return false;
    return finishedChanged || justFinished;
  }

  function renderHistory(hist) {
    const pnl = hist.pnl || {};
    const legs = hist.leg_stats || {};
    const wr = legs.win_rate == null ? "—" : `${(Number(legs.win_rate) * 100).toFixed(1)}%`;
    const implied = legs.implied_rate == null ? "—" : `${(Number(legs.implied_rate) * 100).toFixed(1)}%`;
    const roi = legs.roi == null ? "—" : `${(Number(legs.roi) * 100).toFixed(1)}%`;
    const legStatsRow = $("leg-stats-row");
    if (legStatsRow) {
      legStatsRow.innerHTML = `
        <span class="badge muted">Logged legs ${legs.logged_legs ?? 0}/${legs.target_legs ?? 100}</span>
        <span class="badge muted">Progress ${legs.progress_pct ?? 0}%</span>
        <span class="badge ok">Leg WR ${wr}</span>
        <span class="badge muted">Implied ${implied}</span>
        <span class="badge ${(Number(legs.roi) || 0) >= 0 ? "ok" : "danger"}">Leg ROI ${roi}</span>
        ${(() => {
          const fade = (legs.by_fade_cold_opp && legs.by_fade_cold_opp.true) || {};
          const fadeWr = fade.win_rate == null ? "—" : `${(Number(fade.win_rate) * 100).toFixed(0)}%`;
          const fadeRoi = fade.roi == null ? "—" : `${(Number(fade.roi) * 100).toFixed(1)}%`;
          return `<span class="badge warn" title="Fade cold opp settled WR / ROI">Fade ${fade.count ?? 0} · WR ${fadeWr} · ROI ${fadeRoi}</span>`;
        })()}
      `;
    }
    const testPnl = pnl.test_single || {};
    const tourneyBadges = Object.values(pnl.by_tournament || {}).map((t) => {
      const name = escapeHtml(t.tournament_name || t.tournament_id || "?");
      const wr = t.win_rate == null ? "—" : `${(Number(t.win_rate) * 100).toFixed(0)}%`;
      const roi = t.roi == null ? "—" : `${(Number(t.roi) * 100).toFixed(0)}%`;
      return `<span class="badge muted" title="Tournament ticket P&L">${name}: ${t.bets ?? 0} bets · WR ${wr} · ROI ${roi} · ${naira(t.pnl_ngn)}</span>`;
    }).join("");
    const legTourneys = Object.values(legs.by_tournament || {}).map((t) => {
      const name = escapeHtml(t.tournament_name || t.tournament_id || "?");
      const clean = t.clean || {};
      const wr = clean.win_rate == null ? "—" : `${(Number(clean.win_rate) * 100).toFixed(0)}%`;
      const roi = clean.roi == null ? "—" : `${(Number(clean.roi) * 100).toFixed(0)}%`;
      return `<span class="badge muted" title="Clean logged legs">${name} clean ${clean.count ?? 0} · WR ${wr} · ROI ${roi}</span>`;
    }).join("");
    if (legStatsRow && legTourneys) {
      legStatsRow.innerHTML += legTourneys;
    }
    $("pnl-row").innerHTML = `
      <span class="badge muted">Open ${pnl.open_tickets ?? 0}</span>
      <span class="badge ok">W ${pnl.wins ?? 0}</span>
      <span class="badge danger">L ${pnl.losses ?? 0}</span>
      <span class="badge muted">Void ${pnl.voids ?? 0}</span>
      <span class="badge muted">Staked ${naira(pnl.staked_ngn)}</span>
      <span class="badge ${(pnl.pnl_ngn || 0) >= 0 ? "ok" : "danger"}">P&amp;L ${naira(pnl.pnl_ngn)}</span>
      <span class="badge muted">Test singles ${testPnl.open_tickets ?? 0} open · P&amp;L ${naira(testPnl.pnl_ngn)}</span>
      ${tourneyBadges}
    `;
    const root = $("ticket-list");
    if (!hist.tickets || !hist.tickets.length) {
      root.innerHTML = `<div class="empty">No tickets yet.</div>`;
    } else {
      root.innerHTML = hist.tickets.slice(0, 12).map((t) => {
        const kind = t.kind || t.mode || "";
        const betType = (t.bet_type || "").toLowerCase();
        const kindBadge = kind === "test_single"
          ? `<span class="badge muted">TEST SINGLE</span> `
          : betType === "single"
            ? `<span class="badge muted">SINGLE</span> `
            : betType === "acca"
              ? `<span class="badge muted">ACCA</span> `
              : "";
        const tourneyBadge = t.tournament_name
          ? `<span class="badge muted">${escapeHtml(t.tournament_name)}</span> `
          : "";
        const legs = (t.legs || []).map((leg) => {
          const score = hist.scorelines.find((s) => s.match_id === leg.match_id);
          let scoreNote = "";
          if (score) {
            const sweep = (score.score_a === 0 && score.score_b === 3) || (score.score_a === 3 && score.score_b === 0);
            const five = (score.score_a === 2 && score.score_b === 3) || (score.score_a === 3 && score.score_b === 2);
            scoreNote = ` · ${score.score_a}-${score.score_b}${sweep ? " (0–3 sweep)" : ""}${five ? " (2–3 five-setter)" : ""}`;
          }
          return `<div class="meta">${escapeHtml(leg.selection || "")} @ ${Number(leg.odds || 0).toFixed(2)}${escapeHtml(scoreNote)}</div>`;
        }).join("");
        return `
          <div class="ticket-card">
            <div class="acca-head">
              <div>
                <div class="code">${kindBadge}${tourneyBadge}${escapeHtml(t.booking_code || "————")}</div>
                <div class="meta">${escapeHtml(t.status)} · ${escapeHtml(t.result || "open")} · ${naira(t.stake_ngn)} @ ${Number(t.total_odds).toFixed(2)}${t.placed_at_display || t.placed_at ? ` · ${escapeHtml(t.placed_at_display || formatSiteClock(t.placed_at))}` : ""}</div>
              </div>
              ${t.status === "open" ? `
                <div class="actions">
                  <button class="secondary btn-settle" data-id="${escapeHtml(t.ticket_id)}" data-result="win" type="button">Win</button>
                  <button class="danger btn-settle" data-id="${escapeHtml(t.ticket_id)}" data-result="loss" type="button">Loss</button>
                  <button class="secondary btn-settle" data-id="${escapeHtml(t.ticket_id)}" data-result="void" type="button">Void</button>
                </div>` : ""}
            </div>
            ${legs}
          </div>
        `;
      }).join("");
      root.querySelectorAll(".btn-settle").forEach((btn) => {
        btn.addEventListener("click", async () => {
          try {
            const out = await api(`/api/tickets/${btn.getAttribute("data-id")}/settle`, {
              method: "POST",
              body: JSON.stringify({ result: btn.getAttribute("data-result") }),
            });
            toast(out.message);
            await refreshAll();
          } catch (err) {
            toast(err.message);
          }
        });
      });
    }
  }

  function formatSiteClock(isoOrDisplay) {
    if (!isoOrDisplay) return "";
    const text = String(isoOrDisplay);
    // Prefer API display like "05:53:30 EST"; else slice HH:MM:SS from local ISO.
    if (/^\d{2}:\d{2}/.test(text) && text.length <= 16) return text;
    const m = text.match(/T(\d{2}:\d{2}:\d{2})/);
    if (m) return `${m[1]} ${siteTzAbbr}`.trim();
    return "";
  }

  function renderActivity(items) {
    const root = $("activity-log");
    if (!items || !items.length) {
      root.innerHTML = `<div class="row">No activity yet.</div>`;
      return;
    }
    root.innerHTML = items.slice(0, 80).map((it) => {
      const cls = it.level === "error" ? "error" : it.level === "warning" ? "warn" : "";
      const clock = it.created_at_display || formatSiteClock(it.created_at) || "——:——:——";
      return `<div class="row ${cls}">[${escapeHtml(clock)}] ${escapeHtml(it.category)} · ${escapeHtml(it.message)}</div>`;
    }).join("");
  }

  async function refreshScanResult() {
    const result = await api("/api/scan/result");
    renderCleanLegs(result.clean_legs || []);
    renderAccas(result.accas || []);
    renderWatch(result.watch_list || []);
    renderRejected(result.rejected || []);
    if (result.status === "PASS") {
      $("pass-box").textContent = `PASS window: ${result.reason}`;
    } else if (result.status === "QUALIFY") {
      $("pass-box").textContent = result.reason;
    } else if (result.status === "ERROR" || result.status === "ABORT_SESSION" || result.status === "HALT") {
      $("pass-box").textContent = `${result.status}: ${result.reason || "see activity log"}`;
    }
  }

  async function refreshAll() {
    const [status, history, activity] = await Promise.all([
      api("/api/status"),
      api("/api/history"),
      api("/api/activity"),
    ]);
    lastScanFinishedAt = (status.scan && status.scan.finished_at) || null;
    lastScanRunning = !!(status.scan && status.scan.running);
    // Respect in-progress settings edits (e.g. scan finished while typing).
    renderStatus(status, { syncSettings: !settingsDirty });
    renderHistory(history);
    renderActivity(activity.items || []);
    if (isPlaceModalOpen()) {
      deferredScanRefresh = true;
    } else {
      await refreshScanResult();
    }
  }

  async function pollScanWhileRunning() {
    try {
      const scan = await api("/api/scan/status");
      $("scan-badge").textContent = scan.phase || "idle";
      $("scan-message").textContent = scan.message || "";
      $("scan-spinner").classList.toggle("on", !!scan.running);
      $("btn-scan").disabled = !!scan.running;
      if (!scan.running) {
        clearInterval(pollTimer);
        pollTimer = null;
        await refreshAll();
        const label = scan.last_status || "done";
        toast(
          scan.phase === "error" || label === "ERROR"
            ? `Scan failed: ${scan.message || label}`
            : `Scan ${label}`
        );
      }
    } catch (err) {
      clearInterval(pollTimer);
      pollTimer = null;
      $("scan-spinner").classList.remove("on");
      $("btn-scan").disabled = false;
      toast(err.message || "Scan status poll failed");
    }
  }

  $("execution-mode").addEventListener("change", () => {
    const live = $("execution-mode").value === "live";
    $("live-confirm-box").classList.toggle("on", live);
  });

  $("btn-login").addEventListener("click", async () => {
    try {
      const out = await api("/api/login", { method: "POST", body: "{}" });
      toast(out.message);
    } catch (err) {
      toast(err.message);
    }
  });

  $("btn-refresh").addEventListener("click", async () => {
    try {
      const sess = await api("/api/refresh", { method: "POST", body: "{}" });
      await refreshAll();
      if (sess.status === "Signed In") {
        toast("Balance refreshed");
      } else {
        toast(sess.detail || `Session: ${sess.status}`);
      }
    } catch (err) {
      toast(err.message);
    }
  });

  $("btn-test-single").addEventListener("click", async () => {
    const stakeEl = $("test-single-stake");
    const resultEl = $("test-single-result");
    const stake = Number(stakeEl && stakeEl.value ? stakeEl.value : 600);
    if (!Number.isFinite(stake) || stake < 100 || stake > 2000) {
      const msg = "Stake must be between ₦100 and ₦2000";
      if (resultEl) resultEl.textContent = msg;
      toast(msg);
      return;
    }
    const ok = window.confirm(
      `Place a LIVE TEST SINGLE for ₦${stake.toFixed(0)}?\n\n` +
        "Uses the top clean leg from the latest scan (or best watch-list leg).\n" +
        "Real money will be placed if Live Auto-Place is confirmed."
    );
    if (!ok) return;
    if (resultEl) resultEl.textContent = "Placing test single…";
    try {
      const out = await api("/api/test-single", {
        method: "POST",
        body: JSON.stringify({ stake_ngn: stake }),
      });
      const msg = out.message || (out.ok ? "Test single placed" : "Test single failed");
      if (resultEl) {
        resultEl.textContent = out.ok
          ? `${msg}${out.booking_code ? ` · ${out.booking_code}` : ""}`
          : msg;
      }
      toast(msg);
      await refreshAll();
    } catch (err) {
      const msg = err.message || "Test single failed";
      if (resultEl) resultEl.textContent = msg;
      toast(msg);
    }
  });

  $("btn-scan").addEventListener("click", async () => {
    try {
      const scan = await api("/api/scan", { method: "POST", body: "{}" });
      if (scan.phase === "error" && !scan.running) {
        toast(scan.message || "Scan could not start");
        await refreshAll();
        return;
      }
      if (!pollTimer) pollTimer = setInterval(pollScanWhileRunning, 1000);
      toast(scan.running ? "Scan started" : (scan.message || "Scan accepted"));
    } catch (err) {
      toast(err.message);
    }
  });

  $("btn-scan-all").addEventListener("click", async () => {
    if (!confirm("Queue a scan for every connected customer?")) return;
    const allButton = $("btn-scan-all");
    allButton.disabled = true;
    $("btn-scan").disabled = true;
    allButton.textContent = "Scanning customers…";
    try {
      const result = await api("/api/scan-all", { method: "POST", body: "{}" });
      const queued = (result.queued || []).join(", ") || "none";
      const skipped = (result.skipped || []).length;
      toast(`Customer scans queued: ${queued}${skipped ? `; skipped ${skipped}` : ""}`);
      const pollAll = setInterval(async () => {
        try {
          const state = await api("/api/scan-all/status");
          const active = (state.items || []).filter((x) => x.running);
          const phaseLabel = (x) => {
            if (!x.running) return x.message || "Ready";
            const labels = { strategy: "Scanning matches…", h2h: "Checking form…", placement: "Applying safeguards…", settle: "Settling tickets…" };
            return labels[x.phase] || "Scanning…";
          };
          const details = (state.items || []).map((x) => `${x.customer_id}: ${phaseLabel(x)}`).join(" · ");
          $("scan-badge").textContent = active.length ? `scanning ${active.length} customers` : "idle";
          $("scan-message").textContent = details || (active.length ? "Customer scans in progress…" : "Customer scans complete");
          if (!active.length) {
            clearInterval(pollAll);
            allButton.disabled = false;
            $("btn-scan").disabled = false;
            allButton.textContent = "Scan All Customers";
          }
        } catch (err) {
          clearInterval(pollAll);
          allButton.disabled = false;
          $("btn-scan").disabled = false;
          allButton.textContent = "Scan All Customers";
          toast(err.message || "Customer scan status unavailable");
        }
      }, 1000);
    } catch (err) {
      allButton.disabled = false;
      $("btn-scan").disabled = false;
      allButton.textContent = "Scan All Customers";
      toast(err.message || "Could not queue customer scans");
    }
  });

  $("btn-save-settings").addEventListener("click", async () => {
    const mode = $("execution-mode").value;
    const body = {
      auto_scan_enabled: $("auto-scan").checked,
      auto_scan_interval_minutes: Number($("auto-interval").value || 30),
      execution_mode: mode,
      strategy_profile: $("strategy-profile") ? $("strategy-profile").value : "alpha",
      customer_login_headed: $("customer-login-browser") ? $("customer-login-browser").value === "headed" : true,
      telegram_clean_leg_alerts: $("telegram-clean-legs")
        ? $("telegram-clean-legs").checked
        : true,
      telegram_forward_chat_ids: $("telegram-forward-chats")
        ? $("telegram-forward-chats").value.trim()
        : "",
      place_accas: $("place-accas") ? $("place-accas").checked : true,
      sync_loss_streak: !!$("sync-loss-streak").checked,
      strategy: {
        stake_pct: Number($("stake-pct").value || 0.025),
        banned_short_odds: 1.35,
        min_leg_odds: 1.45,
        max_leg_odds: 1.99,
        excluded_odds_min: 0.0,
        excluded_odds_max: -1.0,
        max_negative_drift: 0.08,
        same_day_net_veto_max: -2,
        same_day_hot_net_min: 2,
        fade_cold_opp_net_max: -2,
        same_day_form_fail_closed: true,
        min_acca_odds: Number($("min-acca-odds") ? $("min-acca-odds").value : 2.0) || 2.0,
        preferred_acca_odds: 4.0,
        max_daily_bets: Number($("max-daily-bets") ? $("max-daily-bets").value : 0) || 0,
        daily_profit_target_pct: (Number($("daily-profit-target-pct") ? $("daily-profit-target-pct").value : 0) || 0) / 100,
        daily_profit_target_ngn: Number($("daily-profit-target-ngn") ? $("daily-profit-target-ngn").value : 0) || 0,
        tournament_ids: ($("tournament-ids") ? $("tournament-ids").value : "36377,32129")
          .split(/[,;\s]+/)
          .map((s) => s.trim())
          .filter(Boolean),
        place_clean_singles: $("place-clean-singles")
          ? $("place-clean-singles").checked
          : true,
        prefer_two_folds: $("prefer-two-folds").checked,
        skip_legs_in_open_bets: $("skip-open-bets") ? $("skip-open-bets").checked : true,
        max_acca_legs: 3,
        h2h_min_meetings: 4,
        h2h_strong_win_rate: 0.65,
        h2h_recent_window: 10,
        h2h_extended_min_win_rate: 0.55,
        all_time_h2h_min_meetings: 20,
        min_all_time_h2h_win_rate: 0.52,
        max_recent_decider_win_share: 0.5,
        min_recent_decider_wins_sample: 3,
        min_recent_h2h_set_win_rate: 0.58,
        max_stale_h2h_days: 21,
        stale_h2h_min_all_time_win_rate: 0.55,
        chase_same_day_streaks: $("chase-streaks").checked,
        max_consecutive_losses: 5,
      },
    };
    const streakOverride = $("loss-streak-override").value;
    if (streakOverride !== "" && streakOverride != null) {
      body.loss_streak_override = Number(streakOverride);
    }
    const deltaBaseEl = $("delta-base-target");
    if (deltaBaseEl && deltaBaseEl.value !== "" && deltaBaseEl.value != null) {
      const deltaBase = Number(deltaBaseEl.value);
      if (Number.isFinite(deltaBase) && deltaBase >= 100) {
        body.delta_base_target_ngn = deltaBase;
      }
    }
    if (mode === "live") {
      body.live_confirm_phrase = $("live-phrase").value;
      body.live_confirm_checkbox = $("live-checkbox").checked;
    }
    try {
      await api("/api/settings", { method: "PUT", body: JSON.stringify(body) });
      $("live-phrase").value = "";
      $("live-checkbox").checked = false;
      $("sync-loss-streak").checked = false;
      settingsDirty = false;
      await refreshAll();
      toast("Settings saved");
    } catch (err) {
      toast(err.message);
    }
  });

  $("btn-reset-streak").addEventListener("click", async () => {
    try {
      const out = await api("/api/kill-switch/reset", { method: "POST", body: "{}" });
      toast(out.message);
      await refreshAll();
    } catch (err) {
      toast(err.message);
    }
  });

  if ($("delta-reset-btn")) {
    $("delta-reset-btn").addEventListener("click", async () => {
      try {
        const out = await api("/api/delta-recovery/reset", { method: "POST", body: "{}" });
        toast(out.message);
        await refreshAll();
      } catch (err) {
        toast(err.message);
      }
    });
  }

  $("btn-telegram").addEventListener("click", async () => {
    try {
      const out = await api("/api/telegram/test", { method: "POST", body: "{}" });
      toast(out.message);
    } catch (err) {
      toast(err.message);
    }
  });

  $("btn-place-cancel").addEventListener("click", closePlaceModal);
  $("btn-place-confirm").addEventListener("click", async () => {
    if (!pendingPlaceId) return;
    try {
      const out = await api(`/api/accas/${pendingPlaceId}/place`, {
        method: "POST",
        body: JSON.stringify({ confirmed: true }),
      });
      toast(out.message);
      closePlaceModal();
      await refreshAll();
    } catch (err) {
      toast(err.message);
    }
  });

  wireSettingsDirtyTracking();
  // Immediate Delta box + stake-% toggle when the operator picks a profile
  // (do not wait for Save /api/settings round-trip).
  if ($("strategy-profile")) {
    $("strategy-profile").addEventListener("change", () => {
      const profile = $("strategy-profile").value || "";
      const delta = {
        step: Number(($("delta-step") && $("delta-step").textContent) || 1),
        cycle_lost_ngn: Number(($("delta-lost") && $("delta-lost").textContent) || 0),
        base_target_ngn: Number(
          ($("delta-base-target") && $("delta-base-target").value) || 2500
        ),
      };
      renderDeltaRecovery(delta, profile);
    });
  }
  refreshAll().catch((err) => toast(err.message));
  statusTimer = setInterval(() => {
    api("/api/status")
      .then(async (status) => {
        const needsDataRefresh = noteScanStateFromStatus(status);
        // Never overwrite unsaved settings edits from the lightweight poll.
        renderStatus(status, { syncSettings: false });
        if (needsDataRefresh) {
          try {
            await refreshDataAfterScan();
          } catch (err) {
            toast(err.message || "Failed to refresh after scan");
          }
        }
      })
      .catch(() => {});
    api("/api/activity").then((a) => renderActivity(a.items || [])).catch(() => {});
  }, 5000);
})();
