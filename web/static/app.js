let currentTab = "current";
let ws = null;
let wsConnected = false;
let wsRetryCount = 0;
let lastData = null;
let selectedStrike = null;
let selectedChurnCombo = "500/200";
let lastHeaderTab = null;
let lastHeaderCombosKey = "";
let lastBodyStructureKey = "";

// Always start in Live mode when opening/refreshing the dashboard.
// Users can still toggle to Simulator for the current session via 'Switch to Sim'.
let forcedSimMode = false;
try { localStorage.removeItem("butterfly_feed_mode"); } catch (e) {}

function isLocalhostHost() {
  const h = window.location.hostname;
  return h === "localhost" || h === "127.0.0.1" || h === "::1";
}

// Chained setTimeout polling state (prevents overlapping in-flight requests)
let pollTimerId = null;
let pollGeneration = 0;
let isAppUnlocked = false;
let isUnlockSubmitting = false;

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatNum(val) {
  return (val !== null && val !== undefined && typeof val === "number" && !Number.isNaN(val))
    ? val.toFixed(2)
    : "-";
}

function getEffectiveModeParam() {
  // Respect explicit Simulator choice; otherwise request 'live' so the server can
  // automatically use UPSTOX_ANALYTICS_TOKEN (1-year token) or browser OAuth token.
  return forcedSimMode ? "sim" : "live";
}

function buildApiHeaders() {
  const headers = { "Accept": "application/json" };
  const storedToken = localStorage.getItem("upstox_access_token");
  if (!forcedSimMode && storedToken) {
    // Pass token in header so it is never logged in URL query strings
    headers["X-Upstox-Token"] = storedToken;
  }
  return headers;
}

function changeChurnCombo(combo) {
  if (!combo) return;
  selectedChurnCombo = combo;

  syncHeaderActiveStates();

  const labelEl = document.getElementById("churn-banner-label");
  if (labelEl) {
    labelEl.innerHTML = `<strong>Live Churning Tracker (${escapeHtml(selectedChurnCombo)}):</strong>`;
  }

  if (lastData) {
    updateChurnLeaderboard(lastData);
    renderTable(lastData);
  }
}

function syncHeaderActiveStates() {
  const sel = document.getElementById("churn-combo-select");
  if (sel && sel.value !== selectedChurnCombo) {
    sel.value = selectedChurnCombo;
  }

  document.querySelectorAll(".combo-clickable-header").forEach(th => {
    const c = th.getAttribute("data-combo");
    th.classList.toggle("active-combo-header", c === selectedChurnCombo);
  });

  document.querySelectorAll(".churn-quick-pill").forEach(pill => {
    const c = pill.getAttribute("data-combo");
    pill.classList.toggle("active", c === selectedChurnCombo);
  });
}

function renderQuickPills(combos) {
  const container = document.getElementById("churn-quick-pills");
  if (!container) return;

  let pillsHtml = "";
  combos.forEach(c => {
    const safeC = escapeHtml(c);
    const isActive = (c === selectedChurnCombo);
    pillsHtml += `
      <button class="churn-quick-pill ${isActive ? 'active' : ''}" 
              data-combo="${safeC}" 
              onclick="changeChurnCombo('${safeC}')" 
              title="Switch Churning column to ${safeC}">
        ${safeC}
      </button>
    `;
  });
  container.innerHTML = pillsHtml;
}

function renderHeader(combos) {
  const thead = document.getElementById("matrix-thead");
  const combosKey = combos.join(",");

  if (lastHeaderTab === currentTab && lastHeaderCombosKey === combosKey && thead.children.length > 0 && thead.querySelector(".churn-header-col")) {
    syncHeaderActiveStates();
    return;
  }

  lastHeaderTab = currentTab;
  lastHeaderCombosKey = combosKey;

  let topHeaderHtml = `<tr><th rowspan="2" class="strike-col">Strike</th>`;
  let subHeaderHtml = `<tr>`;

  combos.forEach(combo => {
    const safeCombo = escapeHtml(combo);
    const isActive = (combo === selectedChurnCombo);
    topHeaderHtml += `
      <th colspan="2" class="group-header combo-clickable-header ${isActive ? 'active-combo-header' : ''}" 
          data-combo="${safeCombo}" 
          onclick="changeChurnCombo('${safeCombo}')" 
          title="Click to switch Churning to ${safeCombo}">
        ${safeCombo}
      </th>
    `;
    subHeaderHtml += `<th>BCmp</th><th>SCmp</th>`;
  });

  if (currentTab === "current") {
    topHeaderHtml += `<th rowspan="2" class="straddle-header-col">Straddle</th>`;
  }

  // Churning column header is shown for BOTH Current and Next Expiries
  const optionsHtml = combos.map(c => {
    const safeC = escapeHtml(c);
    return `<option value="${safeC}" ${c === selectedChurnCombo ? 'selected' : ''}>${safeC}</option>`;
  }).join("");

  topHeaderHtml += `
    <th class="group-header churn-header-col">
      Churning
      <select id="churn-combo-select" class="churn-combo-select" onchange="changeChurnCombo(this.value)" onclick="event.stopPropagation()">
        ${optionsHtml}
      </select>
    </th>
  `;
  subHeaderHtml += `<th class="churn-sub-col">Count &bull; Range</th>`;

  topHeaderHtml += `</tr>`;
  subHeaderHtml += `</tr>`;
  thead.innerHTML = topHeaderHtml + subHeaderHtml;

  renderQuickPills(combos);
  syncHeaderActiveStates();
}

function selectStrike(strike) {
  if (selectedStrike === strike) {
    selectedStrike = null;
  } else {
    selectedStrike = strike;
  }
  if (lastData) {
    renderTable(lastData);
  }
}

function stopHttpPolling() {
  pollGeneration++;
  if (pollTimerId !== null) {
    clearTimeout(pollTimerId);
    pollTimerId = null;
  }
}

function startHttpPolling() {
  stopHttpPolling();
  const gen = pollGeneration;
  const st = document.getElementById("ws-status");
  if (st && !lastData) {
    st.textContent = forcedSimMode ? "Loading Simulator..." : "Loading Upstox Live...";
    st.style.color = "#38bdf8";
  }
  console.log("Using HTTP polling for matrix updates...");

  const pollOnce = async () => {
    if (gen !== pollGeneration || wsConnected) return;

    const modeParam = getEffectiveModeParam();
    const delayMs = modeParam === "live" ? 2000 : 1000;

    try {
      const res = await fetch(`/api/matrix-state?mode=${encodeURIComponent(modeParam)}`, {
        method: "GET",
        headers: buildApiHeaders(),
        cache: "no-store"
      });
      if (gen !== pollGeneration || wsConnected) return;

      if (res.status === 401) {
        showLockScreen("Session locked. Enter passcode to continue.");
        return;
      }

      if (res.ok) {
        const data = await res.json();
        lastData = data;

        // Only clear stored token when Upstox explicitly returned HTTP 401/403 (token_expired)
        if (data.token_expired === true) {
          localStorage.removeItem("upstox_access_token");
          localStorage.setItem("butterfly_feed_mode", "sim");
          forcedSimMode = true;
        }
        updateDashboard(data);
      }
    } catch (e) {
      console.warn("Polling error:", e);
    }

    if (gen === pollGeneration && !wsConnected) {
      pollTimerId = setTimeout(pollOnce, delayMs);
    }
  };

  pollOnce();
}

function connectWebSocket() {
  // On Vercel / remote HTTPS hosts, start HTTP polling immediately (zero WS delay or empty serverless socket)
  if (!isLocalhostHost()) {
    wsConnected = false;
    startHttpPolling();
    return;
  }

  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  try {
    ws = new WebSocket(`${protocol}//${window.location.host}/ws`);
  } catch (e) {
    wsConnected = false;
    startHttpPolling();
    return;
  }

  ws.onopen = () => {
    wsConnected = true;
    wsRetryCount = 0;
    stopHttpPolling();
    const st = document.getElementById("ws-status");
    if (st) {
      st.textContent = "Connected (Live)";
      st.style.color = "#10b981";
    }
  };

  ws.onmessage = (event) => {
    const data = JSON.parse(event.data);
    lastData = data;
    updateDashboard(data);
  };

  ws.onclose = () => {
    wsConnected = false;
    wsRetryCount++;
    if (wsRetryCount >= 2) {
      startHttpPolling();
    } else {
      setTimeout(connectWebSocket, 1500);
    }
  };

  ws.onerror = () => {
    wsConnected = false;
    if (ws) ws.close();
  };
}

function switchTab(tab) {
  currentTab = tab;
  document.getElementById("tab-current").classList.toggle("active", tab === "current");
  document.getElementById("tab-next").classList.toggle("active", tab === "next");
  lastHeaderTab = null;
  lastBodyStructureKey = "";

  if (lastData) {
    const combos = (tab === "current") ? lastData.combos_current : lastData.combos_next;
    if (combos && combos.length > 0 && !combos.includes(selectedChurnCombo)) {
      selectedChurnCombo = (tab === "current") ? "500/200" : combos[0];
      const labelEl = document.getElementById("churn-banner-label");
      if (labelEl) {
        labelEl.innerHTML = `<strong>Live Churning Tracker (${escapeHtml(selectedChurnCombo)}):</strong>`;
      }
    }
    updateChurnLeaderboard(lastData);
    renderTable(lastData);
  }
}

function updateChurnLeaderboard(data) {
  const churnContainer = document.getElementById("churn-items-container");
  if (!churnContainer) return;

  const items = (data.churn_leaderboards && data.churn_leaderboards[selectedChurnCombo])
    ? data.churn_leaderboards[selectedChurnCombo]
    : (data.churn_leaderboard || []);

  const safeCombo = escapeHtml(selectedChurnCombo);
  let chipsHtml = "";
  items.forEach(item => {
    if (item.churn_count > 0 || item.price_range > 0 || (item.max_price && item.max_price > 0)) {
      const dirSymbol = item.current_direction === "UP" ? "▲" : (item.current_direction === "DOWN" ? "▼" : "");
      const dirClass = item.current_direction === "UP" ? "dir-up" : (item.current_direction === "DOWN" ? "dir-down" : "");
      chipsHtml += `
        <div class="churn-chip" onclick="openChurnModal(${Number(item.strike)}, '${safeCombo}')" title="Click to view full churn log for strike ${Number(item.strike)} (${safeCombo})">
          <strong>Strike ${Number(item.strike)}</strong>
          <span class="churn-count-badge">${Number(item.churn_count)} Churns</span>
          <span class="churn-range-text">[${Number(item.min_price).toFixed(2)} ⇄ ${Number(item.max_price).toFixed(2)}]</span>
          <span style="font-size: 0.75rem; color: #94a3b8;">(Δ ${Number(item.price_range).toFixed(2)})</span>
          <span class="${dirClass}">${dirSymbol}</span>
        </div>
      `;
    }
  });

  churnContainer.innerHTML = chipsHtml || `<span class="churn-empty">Tracking live round-trip swings across strikes for ${safeCombo}...</span>`;
}

function syncToggleButton(data) {
  const btn = document.getElementById("btn-toggle-feed");
  if (!btn) return;

  const isLive = !!(data && data.feed_mode && data.feed_mode.includes("Upstox Live"));
  const isExpired = !!(data && data.token_expired);
  const hasServerToken = !!(data && data.server_token_configured);
  const storedToken = localStorage.getItem("upstox_access_token");

  if (isLive) {
    btn.textContent = "Switch to Sim";
    btn.style.background = "#10b981";
    btn.style.color = "#fff";
  } else if (isExpired || (!wsConnected && !storedToken && !hasServerToken)) {
    btn.textContent = "Login Upstox (Live)";
    btn.style.background = "#2563eb";
    btn.style.color = "#fff";
  } else {
    btn.textContent = "Switch to Live";
    btn.style.background = "#2563eb";
    btn.style.color = "#fff";
  }
}

function updateSellSignalsBanner(data) {
  const banner = document.getElementById("sell-signals-banner");
  const listEl = document.getElementById("sell-signals-list");
  if (!banner || !listEl) return;

  const signals = Array.isArray(data.sell_signals) ? data.sell_signals : [];
  if (signals.length === 0) {
    banner.style.display = "none";
    listEl.innerHTML = "";
    return;
  }

  let html = "";
  signals.forEach(sig => {
    const [gap, wing] = String(sig.combo).split(" ")[0].split("/").map(Number);
    const safeCombo = escapeHtml(sig.combo);
    const safeTarget = escapeHtml(sig.target_label || "");
    const safeSection = escapeHtml(sig.section || "current");
    html += `
      <span class="sell-signal-chip" onclick="if (currentTab !== '${safeSection}') switchTab('${safeSection}'); openStrategyModal(${Number(sig.strike)}, ${gap}, ${wing});" title="Click to inspect 6-leg strategy for ${safeCombo} at ATM ${Number(sig.strike)}">
        SELL ${safeCombo} @ ATM ${Number(sig.strike)} | SCmp ${Number(sig.scmp).toFixed(2)} (Target ${safeTarget})
      </span>
    `;
  });
  listEl.innerHTML = html;
  banner.style.display = "flex";
}

function updateDashboard(data) {
  // Update Spot
  if (data.spot) {
    const spotEl = document.getElementById("spot-price");
    const formattedSpot = data.spot.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (spotEl && spotEl.textContent !== formattedSpot) {
      spotEl.textContent = formattedSpot;
      spotEl.classList.remove("flash-spot");
      void spotEl.offsetWidth;
      spotEl.classList.add("flash-spot");
    }
  }

  // Update Feed Badge and Status
  const badge = document.getElementById("feed-badge");
  const wsStatus = document.getElementById("ws-status");
  const mktBanner = document.getElementById("market-closed-banner");

  if (data.feed_mode && badge) {
    badge.textContent = data.feed_mode;
    if (data.feed_mode.includes("Upstox Live")) {
      badge.className = "badge badge-live";

      // Check IST market hours (Mon-Fri 09:15 - 15:30 IST)
      const now = new Date();
      const istTime = new Date(now.getTime() + (now.getTimezoneOffset() * 60000) + (5.5 * 3600 * 1000));
      const hours = istTime.getHours();
      const mins = istTime.getMinutes();
      const isWeekday = istTime.getDay() >= 1 && istTime.getDay() <= 5;
      const isMarketOpen = isWeekday && ((hours > 9 || (hours === 9 && mins >= 15)) && (hours < 15 || (hours === 15 && mins <= 30)));

      if (!isMarketOpen) {
        if (wsStatus) {
          wsStatus.textContent = "Market Closed (Closing LTP)";
          wsStatus.style.color = "#f59e0b";
        }
        if (mktBanner) mktBanner.style.display = "flex";
      } else {
        if (wsStatus) {
          wsStatus.textContent = wsConnected ? "Upstox Live (WS)" : "Upstox Live (REST)";
          wsStatus.style.color = "#10b981";
        }
        if (mktBanner) mktBanner.style.display = "none";
      }
    } else {
      badge.className = "badge badge-sim";
      if (wsStatus) {
        wsStatus.textContent = "Simulator (Active)";
        wsStatus.style.color = "#38bdf8";
      }
      if (mktBanner) mktBanner.style.display = "none";
    }
  }

  syncToggleButton(data);

  // Update Auth / Fallback Banner
  const authBanner = document.getElementById("auth-alert-banner");
  if (authBanner) {
    if (data.auth_error) {
      authBanner.style.display = "flex";
      const msgEl = document.getElementById("auth-alert-msg");
      if (msgEl) msgEl.textContent = data.auth_error;
    } else {
      authBanner.style.display = "none";
    }
  }

  // Update ATM Strike
  if (data.atm_strike) {
    const atmEl = document.getElementById("atm-strike");
    const formattedAtm = data.atm_strike.toLocaleString();
    if (atmEl && atmEl.textContent !== formattedAtm) {
      atmEl.textContent = formattedAtm;
      atmEl.classList.remove("flash-spot");
      void atmEl.offsetWidth;
      atmEl.classList.add("flash-spot");
    }
  }

  // Update Active ATM Sell Signals, Live Churn Leaderboard & Table
  updateSellSignalsBanner(data);
  updateChurnLeaderboard(data);
  renderTable(data);
}

function buildChurnCellHtml(row) {
  const cCount = row[`${selectedChurnCombo}_churn_count`] ?? row["churn_count"] ?? 0;
  const cRange = row[`${selectedChurnCombo}_churn_range`] ?? row["churn_range"] ?? 0;
  const cMin = typeof row[`${selectedChurnCombo}_churn_min`] === "number" ? row[`${selectedChurnCombo}_churn_min`] : (typeof row["churn_min"] === "number" ? row["churn_min"] : 0);
  const cMax = typeof row[`${selectedChurnCombo}_churn_max`] === "number" ? row[`${selectedChurnCombo}_churn_max`] : (typeof row["churn_max"] === "number" ? row["churn_max"] : 0);
  const cPhase = row[`${selectedChurnCombo}_churn_phase`] || row["churn_phase"] || "INITIALIZING";

  let phaseBadge = '<span class="churn-phase-pill phase-idle">-</span>';
  if (cPhase === "AT_HIGH") {
    phaseBadge = '<span class="churn-phase-pill phase-high">▲AT HIGH</span>';
  } else if (cPhase === "DROPPING_TO_LOW") {
    phaseBadge = '<span class="churn-phase-pill phase-dropping">▼TO LOW</span>';
  } else if (cPhase === "AT_LOW") {
    phaseBadge = '<span class="churn-phase-pill phase-low">●HIT LOW</span>';
  }

  if (cCount > 0 || cRange > 0 || cMax > 0) {
    return `
      <div class="churn-cell-layout">
        <span class="churn-count-badge" title="${cCount} Completed Churns (Highest to Lowest Level)">${cCount}x</span>
        <span class="churn-range-text">${cMin.toFixed(2)} ⇄ ${cMax.toFixed(2)}</span>
        ${phaseBadge}
      </div>
    `;
  }
  return '<span style="color: #475569; font-size: 0.75rem;">-</span>';
}

function renderTable(data) {
  const combos = currentTab === "current" ? data.combos_current : data.combos_next;
  const rows = currentTab === "current" ? data.current : data.next;
  if (!combos || !rows) return;

  renderHeader(combos);

  const tbody = document.getElementById("matrix-tbody");
  const strikesKey = rows.map(r => `${r.Strike}:${r.is_atm ? 1 : 0}:${r.offset_from_atm}`).join(",");
  const structureKey = `${currentTab}|${combos.join(",")}|${strikesKey}`;

  // Fast in-place update when row strikes and columns have not changed
  // Eliminates hover flicker and dropped clicks during 500ms-1000ms ticks
  if (lastBodyStructureKey === structureKey && tbody.rows.length === rows.length) {
    const safeChurnCombo = escapeHtml(selectedChurnCombo);
    rows.forEach((row, rIdx) => {
      const tr = tbody.rows[rIdx];
      const strike = row["Strike"];
      const isAtm = !!row["is_atm"];
      const isSelected = (selectedStrike !== null && Number(strike) === Number(selectedStrike));

      let rowClass = "";
      if (isAtm && isSelected) rowClass = "atm-row selected-row";
      else if (isAtm) rowClass = "atm-row";
      else if (isSelected) rowClass = "selected-row";
      if (tr.className !== rowClass) tr.className = rowClass;

      const strikeCell = tr.cells[0];
      const strikeClass = `strike-col${isAtm ? ' atm-strike-col' : ''}${isSelected ? ' selected-strike-col' : ''}`;
      if (strikeCell.className !== strikeClass) strikeCell.className = strikeClass;

      let cIdx = 1;
      combos.forEach(combo => {
        const bcmp = row[`${combo}_BCmp`];
        const scmp = row[`${combo}_SCmp`];
        const isPeak = !!row[`${combo}_SCmp_Peak`];
        const sellTarget = row[`${combo}_Sell_Target`];

        const bcmpStr = formatNum(bcmp);
        const scmpStr = formatNum(scmp);

        const bCell = tr.cells[cIdx++];
        if (bCell.textContent !== bcmpStr) bCell.textContent = bcmpStr;

        const sCell = tr.cells[cIdx++];
        const peakClass = isPeak ? "scmp-cell scmp-peak-alert" : "scmp-cell";
        if (sCell.className !== peakClass) sCell.className = peakClass;
        if (sCell.textContent !== scmpStr) sCell.textContent = scmpStr;
        const scmpTitle = isPeak
          ? `ATM SELL SIGNAL: ${combo} at ATM ${strike} hit SCmp ${scmpStr} (Target: ${sellTarget})!`
          : (isAtm && sellTarget
            ? `Click to inspect 6-leg strategy (SCmp: ${scmpStr} | ATM Sell Target: ${sellTarget})`
            : `Click to inspect 6-leg strategy (SCmp: ${scmpStr})`);
        if (sCell.title !== scmpTitle) sCell.title = scmpTitle;
      });

      if (currentTab === "current") {
        const strdCell = tr.cells[cIdx++];
        const strdStr = formatNum(row["Straddle"]);
        if (strdCell.textContent !== strdStr) strdCell.textContent = strdStr;
      }

      const churnCell = tr.cells[cIdx];
      churnCell.setAttribute("onclick", `openChurnModal(${Number(strike)}, '${safeChurnCombo}')`);
      churnCell.title = `Click to view completed churn log for strike ${strike} (${selectedChurnCombo})`;
      const newChurnHtml = buildChurnCellHtml(row);
      if (churnCell.dataset.lastHtml !== newChurnHtml) {
        churnCell.innerHTML = newChurnHtml;
        churnCell.dataset.lastHtml = newChurnHtml;
      }
    });
    return;
  }

  // Structural rebuild (first load, tab switch, or ATM shift)
  lastBodyStructureKey = structureKey;
  const safeChurnCombo = escapeHtml(selectedChurnCombo);
  let bodyHtml = "";

  rows.forEach(row => {
    const strike = row["Strike"];
    const isAtm = !!row["is_atm"];
    const isSelected = (selectedStrike !== null && Number(strike) === Number(selectedStrike));
    const offset = row["offset_from_atm"];
    const offsetBadge = isAtm
      ? '<span class="atm-badge">ATM</span>'
      : (offset !== undefined ? `<span class="offset-badge">${offset > 0 ? '+' : ''}${offset}</span>` : '');

    let rowClass = "";
    if (isAtm && isSelected) rowClass = "atm-row selected-row";
    else if (isAtm) rowClass = "atm-row";
    else if (isSelected) rowClass = "selected-row";

    bodyHtml += `<tr class="${rowClass}">
      <td class="strike-col${isAtm ? ' atm-strike-col' : ''}${isSelected ? ' selected-strike-col' : ''}" onclick="selectStrike(${Number(strike)})" title="Click to highlight strike ${Number(strike)}">
        ${Number(strike)} ${offsetBadge}
      </td>`;

    combos.forEach(combo => {
      const bcmp = row[`${combo}_BCmp`];
      const scmp = row[`${combo}_SCmp`];
      const isPeak = !!row[`${combo}_SCmp_Peak`];
      const sellTarget = row[`${combo}_Sell_Target`];

      const bcmpStr = formatNum(bcmp);
      const scmpStr = formatNum(scmp);

      const [gap, wing] = combo.split(" ")[0].split("/").map(Number);
      const peakClass = isPeak ? "scmp-cell scmp-peak-alert" : "scmp-cell";
      const scmpTitle = isPeak
        ? `ATM SELL SIGNAL: ${combo} at ATM ${strike} hit SCmp ${scmpStr} (Target: ${sellTarget})!`
        : (isAtm && sellTarget
          ? `Click to inspect 6-leg strategy (SCmp: ${scmpStr} | ATM Sell Target: ${sellTarget})`
          : `Click to inspect 6-leg strategy (SCmp: ${scmpStr})`);

      bodyHtml += `
        <td class="bcmp-cell" onclick="openStrategyModal(${Number(strike)}, ${gap}, ${wing})">${bcmpStr}</td>
        <td class="${peakClass}" onclick="openStrategyModal(${Number(strike)}, ${gap}, ${wing})" title="${escapeHtml(scmpTitle)}">${scmpStr}</td>
      `;
    });

    if (currentTab === "current") {
      const strdStr = formatNum(row["Straddle"]);
      bodyHtml += `<td class="straddle-cell">${strdStr}</td>`;
    }

    const churnCellContent = buildChurnCellHtml(row);
    bodyHtml += `
      <td class="churn-table-col" onclick="openChurnModal(${Number(strike)}, '${safeChurnCombo}')" title="Click to view completed churn log for strike ${Number(strike)} (${safeChurnCombo})">
        ${churnCellContent}
      </td>
    </tr>`;
  });

  tbody.innerHTML = bodyHtml;
}

async function openStrategyModal(center, gap, wing) {
  selectedStrike = center;
  if (lastData) {
    renderTable(lastData);
  }
  document.getElementById("modal-center").value = center;
  document.getElementById("modal-gap").value = gap;
  document.getElementById("modal-wing").value = wing;

  try {
    const modeParam = getEffectiveModeParam();
    const url = `/api/strategy-details?center=${encodeURIComponent(center)}&gap=${encodeURIComponent(gap)}&wing=${encodeURIComponent(wing)}&expiry=${encodeURIComponent(currentTab)}&mode=${encodeURIComponent(modeParam)}`;
    const res = await fetch(url, { headers: buildApiHeaders(), cache: "no-store" });
    const data = await res.json();

    const bcmpDisp = formatNum(data.bcmp);
    const scmpDisp = formatNum(data.scmp);
    const spreadDisp = formatNum(data.spread);

    document.getElementById("modal-bcmp").textContent = bcmpDisp;
    document.getElementById("modal-scmp").textContent = scmpDisp;
    document.getElementById("modal-spread").textContent = spreadDisp;

    const legsTbody = document.getElementById("modal-legs-tbody");
    let legsHtml = "";

    (data.legs || []).forEach(leg => {
      const actionBadge = leg.action === "BUY" ? '<span class="badge-buy">BUY</span>' : '<span class="badge-sell">SELL</span>';
      const bidCheckbox = leg.is_bidding ? '<input type="checkbox" checked disabled>' : '<input type="checkbox" disabled>';

      legsHtml += `
        <tr>
          <td>${Number(leg.leg_number)}</td>
          <td>${escapeHtml(leg.option_type)}</td>
          <td>${escapeHtml(leg.expiry)}</td>
          <td style="font-weight: 700;">${Number(leg.strike)}</td>
          <td>${actionBadge}</td>
          <td>${Number(leg.ratio)}</td>
          <td style="color: #f43f5e; font-weight: 600;">${Number(leg.bid).toFixed(2)}</td>
          <td style="color: #10b981; font-weight: 600;">${Number(leg.ask).toFixed(2)}</td>
          <td>${Number(leg.ltp).toFixed(2)}</td>
          <td style="text-align: center;">${bidCheckbox}</td>
        </tr>
      `;
    });

    legsTbody.innerHTML = legsHtml;

    // Detailed formula explanation (handles 0.00 cleanly via formatNum)
    if (data.legs && data.legs.length === 6) {
      const l = data.legs;
      document.getElementById("formula-bcmp").textContent =
        `BCmp = -(Ask(${l[0].option_type} ${l[0].strike}) - 2*Bid(${l[1].option_type} ${l[1].strike}) + Ask(${l[2].option_type} ${l[2].strike}) + Ask(${l[3].option_type} ${l[3].strike}) - 2*Bid(${l[4].option_type} ${l[4].strike}) + Ask(${l[5].option_type} ${l[5].strike}))\n` +
        `     = -(${l[0].ask.toFixed(2)} - 2*${l[1].bid.toFixed(2)} + ${l[2].ask.toFixed(2)} + ${l[3].ask.toFixed(2)} - 2*${l[4].bid.toFixed(2)} + ${l[5].ask.toFixed(2)}) = ${bcmpDisp}`;

      document.getElementById("formula-scmp").textContent =
        `SCmp = +(Bid(${l[0].option_type} ${l[0].strike}) - 2*Ask(${l[1].option_type} ${l[1].strike}) + Bid(${l[2].option_type} ${l[2].strike}) + Bid(${l[3].option_type} ${l[3].strike}) - 2*Ask(${l[4].option_type} ${l[4].strike}) + Bid(${l[5].option_type} ${l[5].strike}))\n` +
        `     = +(${l[0].bid.toFixed(2)} - 2*${l[1].ask.toFixed(2)} + ${l[2].bid.toFixed(2)} + ${l[3].bid.toFixed(2)} - 2*${l[4].ask.toFixed(2)} + ${l[5].bid.toFixed(2)}) = ${scmpDisp}`;
    }

    document.getElementById("strategy-modal").style.display = "flex";
  } catch (err) {
    console.error("Failed to load strategy details:", err);
  }
}

async function openChurnModal(strike, combo = selectedChurnCombo) {
  selectedStrike = strike;
  if (lastData) renderTable(lastData);

  document.getElementById("churn-modal-subtitle").textContent = `(Strike: ${strike} | Combo: ${combo})`;
  try {
    const modeParam = getEffectiveModeParam();
    const url = `/api/strike-swings?strike=${encodeURIComponent(strike)}&combo=${encodeURIComponent(combo)}&mode=${encodeURIComponent(modeParam)}`;
    const res = await fetch(url, { headers: buildApiHeaders(), cache: "no-store" });
    const data = await res.json();

    document.getElementById("cm-cycles").textContent = `${data.churn_count || 0} Churns`;
    document.getElementById("cm-high").textContent = `${(data.max_price || 0).toFixed(2)}`;
    document.getElementById("cm-low").textContent = `${(data.min_price || 0).toFixed(2)}`;
    document.getElementById("cm-range").textContent = `${(data.price_range || 0).toFixed(2)} pts`;

    const tbody = document.getElementById("churn-modal-tbody");
    let html = "";
    if (data.completed_churns && data.completed_churns.length > 0) {
      data.completed_churns.slice().reverse().forEach(c => {
        html += `
          <tr>
            <td style="font-weight: 700; color: #fbbf24;">Churn #${Number(c.churn_id)}</td>
            <td style="color: #94a3b8; font-family: monospace;">${escapeHtml(c.time)}</td>
            <td style="font-weight: 700; font-family: monospace; color: #10b981;">${Number(c.from_level).toFixed(2)}</td>
            <td style="font-weight: 700; font-family: monospace; color: #f43f5e;">${Number(c.to_level).toFixed(2)}</td>
            <td style="color: #38bdf8; font-weight: 700; font-family: monospace;">${Number(c.points).toFixed(2)} pts</td>
            <td><span class="badge" style="background: rgba(16, 185, 129, 0.2); border: 1px solid #10b981; color: #34d399; font-size: 0.72rem; padding: 2px 6px; border-radius: 3px; font-weight: 700;">ONE CHURN COMPLETE</span></td>
          </tr>
        `;
      });
    } else {
      const curPhase = escapeHtml(data.current_phase || "BUILDING_RANGE");
      html = `<tr><td colspan="6" style="text-align: center; color: #94a3b8; padding: 24px; line-height: 1.6;">
        <div style="font-size: 0.95rem; margin-bottom: 6px;">Live Channel: <strong style="color: #10b981;">Highest: ${(data.max_price || 0).toFixed(2)}</strong> &bull; <strong style="color: #f43f5e;">Lowest: ${(data.min_price || 0).toFixed(2)}</strong></div>
        Current Phase: <strong style="color: #fbbf24;">${curPhase}</strong><br>
        <span style="font-size: 0.8rem; color: #64748b;">A churn completes when price rises to the Highest Level CMP and then drops down to hit the Lowest Level CMP.</span>
      </td></tr>`;
    }
    tbody.innerHTML = html;
    document.getElementById("churn-modal").style.display = "flex";
  } catch (err) {
    console.error("Failed to load churn swings:", err);
  }
}

function closeModal() {
  const modal = document.getElementById("strategy-modal");
  if (modal) modal.style.display = "none";
}

function closeChurnModal() {
  const modal = document.getElementById("churn-modal");
  if (modal) modal.style.display = "none";
}

window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeModal();
    closeChurnModal();
  }
});

async function toggleFeedMode() {
  const btn = document.getElementById("btn-toggle-feed");
  const storedToken = localStorage.getItem("upstox_access_token");
  const isCurrentlyLive = !!(lastData && lastData.feed_mode && lastData.feed_mode.includes("Upstox Live"));
  const isExpired = !!(lastData && lastData.token_expired);

  // ── Case 1: Localhost WebSocket Server (Stateful Backend) ──────────────────
  if (wsConnected) {
    if (isCurrentlyLive) {
      forcedSimMode = true;
      localStorage.setItem("butterfly_feed_mode", "sim");
      try {
        await fetch("/api/switch-feed?mode=sim", { method: "POST" });
      } catch (err) {
        console.error("Failed to switch to simulator:", err);
      }
    } else {
      if (isExpired) {
        if (btn) { btn.textContent = "Redirecting to Login..."; btn.style.background = "#f59e0b"; }
        window.location.href = "/login";
        return;
      }
      forcedSimMode = false;
      localStorage.setItem("butterfly_feed_mode", "live");
      try {
        const headers = {};
        if (storedToken) headers["X-Upstox-Token"] = storedToken;
        const res = await fetch("/api/switch-feed?mode=upstox", { method: "POST", headers });
        const result = await res.json();
        if (result.token_expired || (result.feed_mode && !result.feed_mode.includes("Upstox Live") && !storedToken)) {
          if (btn) { btn.textContent = "Redirecting to Login..."; btn.style.background = "#f59e0b"; }
          window.location.href = "/login";
        }
      } catch (err) {
        console.error("Failed to switch to Upstox Live:", err);
      }
    }
    return;
  }

  // ── Case 2: Vercel Serverless (HTTP Polling) ───────────────────────────────
  const hasServerToken = !!(lastData && lastData.server_token_configured);
  const currentlyInSim = forcedSimMode || (!storedToken && !hasServerToken) || isExpired;
  if (currentlyInSim) {
    if ((storedToken || hasServerToken) && !isExpired) {
      forcedSimMode = false;
      localStorage.setItem("butterfly_feed_mode", "live");
      if (btn) { btn.textContent = "Switch to Sim"; btn.style.background = "#10b981"; }
      startHttpPolling();
    } else {
      if (btn) { btn.textContent = "Redirecting to Login..."; btn.style.background = "#f59e0b"; }
      window.location.href = "/login";
    }
  } else {
    forcedSimMode = true;
    localStorage.setItem("butterfly_feed_mode", "sim");
    if (btn) { btn.textContent = "Switch to Live"; btn.style.background = "#2563eb"; }
    startHttpPolling();
  }
}

// React instantly when user logs into Upstox in another tab
window.addEventListener("storage", (e) => {
  if (e.key === "upstox_access_token" && e.newValue) {
    forcedSimMode = false;
    localStorage.setItem("butterfly_feed_mode", "live");
    const btn = document.getElementById("btn-toggle-feed");
    if (btn) { btn.textContent = "Switch to Sim"; btn.style.background = "#10b981"; }
    if (!wsConnected) {
      startHttpPolling();
    } else {
      fetch("/api/switch-feed?mode=upstox", {
        method: "POST",
        headers: { "X-Upstox-Token": e.newValue }
      }).catch(() => {});
    }
  }
});

function showLockScreen(errorMsg = "") {
  isAppUnlocked = false;
  stopHttpPolling();
  if (ws) {
    try { ws.close(); } catch (e) {}
    ws = null;
  }
  wsConnected = false;

  const overlay = document.getElementById("welcome-lock-screen");
  const errEl = document.getElementById("lock-error");
  const input = document.getElementById("lock-passcode-input");
  if (overlay) overlay.style.display = "flex";
  if (errEl) errEl.textContent = errorMsg || "";
  if (input) {
    input.value = "";
    setTimeout(() => input.focus(), 50);
  }
}

function hideLockScreenAndStart() {
  isAppUnlocked = true;
  const overlay = document.getElementById("welcome-lock-screen");
  const errEl = document.getElementById("lock-error");
  if (overlay) overlay.style.display = "none";
  if (errEl) errEl.textContent = "";
  syncToggleButton(lastData);
  connectWebSocket();
}

async function submitPasscode() {
  if (isUnlockSubmitting) return;
  const input = document.getElementById("lock-passcode-input");
  const errEl = document.getElementById("lock-error");
  const btn = document.getElementById("lock-submit-btn");
  const card = document.getElementById("lock-card");
  if (!input) return;

  const code = (input.value || "").trim();
  if (!code) {
    if (errEl) errEl.textContent = "Please enter the 4-digit passcode.";
    input.focus();
    return;
  }

  isUnlockSubmitting = true;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Verifying...";
  }
  if (errEl) errEl.textContent = "";

  try {
    const res = await fetch("/api/unlock", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ passcode: code }),
      cache: "no-store"
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.unlocked) {
      hideLockScreenAndStart();
    } else {
      if (errEl) errEl.textContent = data.error || "Incorrect passcode. Please try again.";
      if (card) {
        card.classList.remove("shake");
        void card.offsetWidth;
        card.classList.add("shake");
      }
      input.value = "";
      input.focus();
    }
  } catch (err) {
    if (errEl) errEl.textContent = "Connection error. Please try again.";
  } finally {
    isUnlockSubmitting = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Unlock Dashboard";
    }
  }
}

async function lockDashboard() {
  try {
    await fetch("/api/lock", { method: "POST", cache: "no-store" });
  } catch (e) {}
  showLockScreen("");
}

async function checkAuthAndBoot() {
  try {
    const res = await fetch("/api/auth-status", { cache: "no-store" });
    if (res.ok) {
      const data = await res.json();
      if (data.unlocked) {
        hideLockScreenAndStart();
        return;
      }
    }
  } catch (e) {}
  showLockScreen("");
}

window.addEventListener("DOMContentLoaded", () => {
  syncToggleButton(null);

  const lockInput = document.getElementById("lock-passcode-input");
  if (lockInput) {
    lockInput.addEventListener("input", () => {
      lockInput.value = lockInput.value.replace(/\D/g, "").slice(0, 4);
      const errEl = document.getElementById("lock-error");
      if (errEl && lockInput.value.length > 0) errEl.textContent = "";
      if (lockInput.value.length === 4) {
        submitPasscode();
      }
    });
  }

  checkAuthAndBoot();

  const stratModal = document.getElementById("strategy-modal");
  if (stratModal) {
    stratModal.addEventListener("click", (e) => {
      if (e.target === stratModal) closeModal();
    });
  }

  const churnModal = document.getElementById("churn-modal");
  if (churnModal) {
    churnModal.addEventListener("click", (e) => {
      if (e.target === churnModal) closeChurnModal();
    });
  }
});
