// JRPD Results Review Panel
// Handles results display, editing, and playback controls

let reviewFontSize = 11;
// Collapsed = title bar + START (when offline) + Done/Quit + action buttons + ✕ only.
// The results list and the secondary header controls are hidden.
let resultsPanelCollapsed = false;
const PREFS_KEY = "jrpd-review-prefs";

// ---- Auto expand/collapse on identification results ----
const JRPD_AUTO_COLLAPSE_MS = 5000;
let jrpdAutoCollapseTimer = null;        // pending collapse timeout
let jrpdAutoCollapseRecheckTimer = null; // re-check while a re-identify job runs
let jrpdAutoExpandActive = false;        // current expansion was made by auto behavior
let jrpdAutoExpandMutedVid = null;       // per-video mute of auto-expand
let jrpdAutoCollapseSuppressed = false;  // Finish latch: panel stays open until the video changes

// ---- Half-screen mode (temporary, in-memory toggle on the panel header) ----
// Never persisted: the snapshot is restored verbatim on the second click.
let jrpdHalfScreenActive = false;
let jrpdHalfScreenSnapshot = null;

// ---- Playback speed controls (main panel) ----
// The override is session-only: forcing 1.0× remembers the rate at the moment
// of the click, and the next toggle restores it. Stepping with +/− cancels it.
const JRPD_SPEED_MIN = 0.25;
const JRPD_SPEED_MAX = 4.0;
const JRPD_SPEED_STEP = 0.25;
let jrpdSpeedRestoreRate = null; // saved rate while forced to 1.0×; null = no override
let jrpdSpeedVideoRef = null;    // video element the ratechange listener is bound to

// ---- Identification engine order (user-reorderable) ----
// Single definition table shared by the ordering dialog, the re-identify
// modal, and jrpdEngineLabel(). The chosen order lives in the panel prefs
// (localStorage), is sent to the server per re-identify click, pushed to a
// running server via /set_engine_order, and carried into a cold-launched
// pipeline via the jrpd:// URL (see jrpdStartClicked).
const JRPD_ENGINE_DEFS = [
    { key: "shazam", emoji: "🎵", label: "Shazam", color: "#ab47bc" },
    { key: "ncm", emoji: "🎧", label: "NetEase Cloud Music", color: "#e60026" },
    { key: "aha", emoji: "🅰️", label: "AHA Music", color: "#26a69a" },
    { key: "acrcloud", emoji: "☁️", label: "ACRCloud", color: "#42a5f5" },
];
const JRPD_DEFAULT_ENGINE_ORDER = JRPD_ENGINE_DEFS.map(d => d.key);

/** Normalize an engine order to a permutation of the known engines. */
function jrpdNormalizeEngineOrder(value) {
    const tokens = Array.isArray(value) ? value : String(value || "").split(",");
    const order = [];
    tokens.forEach(tok => {
        const key = String(tok || "").trim().toLowerCase();
        if (JRPD_DEFAULT_ENGINE_ORDER.includes(key) && !order.includes(key)) order.push(key);
    });
    JRPD_DEFAULT_ENGINE_ORDER.forEach(key => { if (!order.includes(key)) order.push(key); });
    return order;
}

/** The user's saved engine order (sanitized; default if unset/corrupt). */
function jrpdGetEngineOrder() {
    try {
        return jrpdNormalizeEngineOrder(loadPanelPrefs().engineOrder);
    } catch (e) {
        return jrpdNormalizeEngineOrder(null);
    }
}

/**
 * Persist a new engine order and best-effort sync a running server (the
 * auto pass reads server-side state per row). Offline failures are silent:
 * localStorage is authoritative and the order is re-sent on ▶ Start / 🔍.
 */
function jrpdSetEngineOrder(order) {
    const normalized = jrpdNormalizeEngineOrder(order);
    savePanelPrefs({ engineOrder: normalized });
    try {
        reviewFetch(getReviewServerUrl() + `/set_engine_order?order=${encodeURIComponent(normalized.join(","))}`)
            .catch(() => {});
    } catch (e) { /* server offline — pref is already saved */ }
    return normalized;
}

// ---- Server URL helpers (YouTube loopback vs Bilibili LAN) ----
function getReviewServerUrl() {
    if (typeof jrpdGetServerBase === "function") return jrpdGetServerBase();
    return window.location.hostname.includes("bilibili.com")
        ? ((typeof JRPD_BILIBILI_HOST !== "undefined") ? JRPD_BILIBILI_HOST : "http://192.168.100.108:5000")
        : ((typeof JRPD_LOCAL_HOST !== "undefined") ? JRPD_LOCAL_HOST : "http://127.0.0.1:5000");
}

/** Cross-platform fetch (uses GM_xmlhttpRequest on Bilibili when available). */
function reviewFetch(url, options) {
    const fetchFn = typeof jrpdFetch !== "undefined" ? jrpdFetch : fetch;
    return fetchFn(url, options);
}

// ---- Bilibili source-info button (only shown for Bilibili sessions) ----
let jrpdBiliSourceBtn = null;

function updateBiliSourceButton() {
    if (!jrpdBiliSourceBtn) return;
    jrpdBiliSourceBtn.style.display =
        (typeof jrpdIsBilibiliSession !== "undefined" && jrpdIsBilibiliSession) ? "" : "none";
}

// ---- Start button: launches the pipeline via the jrpd:// protocol handler ----
// Windows maps jrpd:// to D:\rpd\jrpd_protocol.py (see setup_protocol.bat),
// which runs label_marks_complete.py in a console window. The page itself is
// never navigated away - the browser shows a one-time "Open jrpd?" allow popup.
let jrpdStartClickedAt = 0;
const JRPD_START_GRACE_MS = 180000; // keep "⏳ Starting…" for 3 min before reverting

function jrpdCurrentVideoId() {
    // The marker loop keeps `vid` (jrpd_state.js) fresh every second; fall back
    // to parsing the URL ourselves (the button can be clicked before that tick).
    try {
        if (typeof vid !== "undefined" && vid) return vid;
    } catch (e) {}
    const hostname = window.location.hostname;
    if (hostname.includes("youtube.com")) {
        return new URLSearchParams(window.location.search).get("v");
    }
    if (hostname.includes("bilibili.com")) {
        const m = window.location.pathname.match(/\/video\/(BV[0-9A-Za-z]+|av\d+|\d+)/);
        if (!m) return null;
        const p = parseInt(new URLSearchParams(window.location.search).get("p"), 10);
        return (!isNaN(p) && p > 1) ? `${m[1]}_p${p}` : m[1];
    }
    return null;
}

function jrpdStartPending() {
    return jrpdStartClickedAt !== 0 && (Date.now() - jrpdStartClickedAt) < JRPD_START_GRACE_MS;
}

/**
 * Reflect the server connection state on the Start button.
 * Online: the button hides (the panel itself shows live status).
 * Offline: visible; reads "⏳ Starting…" while a launch request is pending.
 * @param {boolean} serverOnline - True when port 5000 answered a poll
 */
function updateStartBtn(serverOnline) {
    const btn = document.getElementById("jrpd-start-btn");
    if (!btn) return;
    if (serverOnline) {
        btn.style.display = "none";
        return;
    }
    const pending = jrpdStartPending();
    btn.style.display = "";
    btn.textContent = pending ? "⏳ Starting…" : "▶ Start";
    btn.style.background = pending ? "#ef6c00" : "#2e7d32";
}

function jrpdStartClicked() {
    const btn = document.getElementById("jrpd-start-btn");
    if (jrpdStartPending()) {
        showToast("Still starting… waiting for the JRPD server (port 5000)", "#ef6c00");
        return;
    }
    const vidId = jrpdCurrentVideoId();
    if (!vidId) {
        showToast("Cannot start: no video ID on this page", "#f44336");
        return;
    }
    jrpdStartClickedAt = Date.now();
    if (btn) updateStartBtn(false);
    // Anchor click → external protocol launch; the page does not navigate.
    try {
        const a = document.createElement("a");
        a.href = "jrpd://" + encodeURIComponent(vidId)
            + "?order=" + encodeURIComponent(jrpdGetEngineOrder().join(","));
        document.body.appendChild(a);
        a.click();
        a.remove();
        showToast(`Launch requested: python label_marks_complete.py ${vidId}`, "#2e7d32");
    } catch (e) {
        jrpdStartClickedAt = 0;
        if (btn) updateStartBtn(false);
        showToast("Could not open the jrpd:// handler", "#f44336");
    }
    // Explicit click: open the panel with the usual auto expand/collapse
    // behavior (5s, cancelled by interaction), bypassing the auto-expand
    // on/off toggle and per-video mute for this expansion only. The user's
    // toggle pref and mute are left untouched for later ident results.
    if (jrpdStartClickedAt !== 0) jrpdExpandPanelWithAutoCollapse();
}

// ---- Panel visibility (available during marking and review) ----
function isResultsPanelVisible() {
    const panel = document.getElementById("jrpd-results-panel");
    return !!panel && panel.style.display !== "none";
}

/**
 * @param {boolean} persist - Whether to persist the visible/collapsed state.
 * @param {boolean|null} collapse - Force a state on open (null = keep current).
 */
function openResultsPanel(persist = true, collapse = null) {
    const panel = document.getElementById("jrpd-results-panel");
    if (!panel) return;
    panel.style.display = "flex";
    if (collapse !== null) setResultsPanelCollapsed(collapse, persist);
    if (persist) savePanelPrefs({ panelVisible: true });
    updatePanelToggleButton();
    fetchResultsFile();
}

function closeResultsPanel() {
    jrpdCancelAutoCollapse();
    const panel = document.getElementById("jrpd-results-panel");
    if (panel) panel.style.display = "none";
    savePanelPrefs({ panelVisible: false });
    hideSongPanels();
    updatePanelToggleButton();
}

function toggleResultsPanel() {
    if (isResultsPanelVisible()) closeResultsPanel();
    else openResultsPanel(true, true); // opening from the control-bar button starts collapsed
}

function updatePanelToggleButton() {
    const btn = document.getElementById("jrpd-panel-toggle-btn");
    if (btn) btn.style.opacity = isResultsPanelVisible() ? "1" : "0.55";
}

function loadPanelPrefs() {
    try {
        const raw = localStorage.getItem(PREFS_KEY);
        if (raw) return JSON.parse(raw);
    } catch (e) {}
    return {};
}

/** Whether the auto expand/collapse feature is enabled (default: on). */
function jrpdAutoExpandEnabled() {
    try {
        return loadPanelPrefs().autoExpandOnIdent !== false;
    } catch (e) {
        return true;
    }
}

/** Cancel any pending auto-collapse and forget that the expansion was automatic. */
function jrpdCancelAutoCollapse() {
    if (jrpdAutoCollapseTimer) {
        clearTimeout(jrpdAutoCollapseTimer);
        jrpdAutoCollapseTimer = null;
    }
    if (jrpdAutoCollapseRecheckTimer) {
        clearInterval(jrpdAutoCollapseRecheckTimer);
        jrpdAutoCollapseRecheckTimer = null;
    }
    jrpdAutoExpandActive = false;
}

/** Mute auto-expand until the video changes (triggered by a manual collapse). */
function jrpdMuteAutoExpandForVideo() {
    const currentVid = (typeof jrpdCurrentVideoId === "function") ? jrpdCurrentVideoId() : null;
    if (!currentVid) return;
    jrpdAutoExpandMutedVid = currentVid;
    showToast("Auto-expand muted for this video", "#ff9800");
}

/** Reflect the on/off state on the header toggle button. */
function updateAutoExpandToggleButton(btn) {
    const button = btn || document.querySelector(".jrpd-auto-expand-btn");
    if (!button) return;
    const on = jrpdAutoExpandEnabled();
    button.textContent = on ? "🔔" : "🔕";
    button.title = on
        ? "Auto-expand on identification: ON (click to turn off)"
        : "Auto-expand on identification: OFF (click to turn on)";
    button.style.opacity = on ? "1" : "0.55";
}

/**
 * Collapse the auto-expanded panel, unless a re-identify job is still running.
 * While a job is active, re-check every 500ms and collapse once it finishes.
 */
function jrpdRunAutoCollapse() {
    jrpdAutoCollapseTimer = null;
    if (jrpdHalfScreenActive) return; // temporary layout owns the panel state
    if (jrpdAutoCollapseSuppressed) { jrpdAutoExpandActive = false; return; } // Finish latch owns the panel
    if (!jrpdAutoExpandActive) return;
    if (typeof identifyActiveJobTs === "function" && identifyActiveJobTs()) {
        if (!jrpdAutoCollapseRecheckTimer) {
            jrpdAutoCollapseRecheckTimer = setInterval(() => {
                if (!jrpdAutoExpandActive) {
                    clearInterval(jrpdAutoCollapseRecheckTimer);
                    jrpdAutoCollapseRecheckTimer = null;
                    return;
                }
                if (typeof identifyActiveJobTs === "function" && identifyActiveJobTs()) return;
                clearInterval(jrpdAutoCollapseRecheckTimer);
                jrpdAutoCollapseRecheckTimer = null;
                jrpdRunAutoCollapse();
            }, 500);
        }
        return;
    }
    jrpdAutoExpandActive = false;
    if (isResultsPanelVisible() && !resultsPanelCollapsed) {
        setResultsPanelCollapsed(true, false);
    }
}

/**
 * Open/expand the panel and arm the auto-collapse timer (the shared core of
 * the ident-result pop-up and the Start button). Never persists the temporary
 * state, so saved user preferences are untouched. When the Finish latch is
 * set the panel just expands and stays open (no timer).
 */
function jrpdExpandPanelWithAutoCollapse() {
    try {
        if (jrpdHalfScreenActive) return; // don't fight the temporary layout

        const panel = document.getElementById("jrpd-results-panel");
        if (!panel) return;

        if (!isResultsPanelVisible()) openResultsPanel(false);
        if (resultsPanelCollapsed) setResultsPanelCollapsed(false, false);
        if (jrpdAutoCollapseSuppressed) {
            jrpdAutoExpandActive = false;
            return;
        }
        jrpdAutoExpandActive = true;

        if (jrpdAutoCollapseTimer) clearTimeout(jrpdAutoCollapseTimer);
        if (jrpdAutoCollapseRecheckTimer) {
            clearInterval(jrpdAutoCollapseRecheckTimer);
            jrpdAutoCollapseRecheckTimer = null;
        }
        jrpdAutoCollapseTimer = setTimeout(jrpdRunAutoCollapse, JRPD_AUTO_COLLAPSE_MS);
    } catch (e) {
        console.warn("JRPD: auto expand failed", e);
    }
}

/**
 * Pop the results panel open for an identification result (match or no match).
 * Never persists the temporary state, so saved user preferences are untouched.
 */
function jrpdAutoExpandOnIdentResult() {
    try {
        if (jrpdHalfScreenActive) return; // don't fight the temporary layout
        if (jrpdAutoCollapseSuppressed) return; // Finish latch: panel stays open
        if (!jrpdAutoExpandEnabled()) return;
        const currentVid = (typeof jrpdCurrentVideoId === "function") ? jrpdCurrentVideoId() : null;
        if (currentVid && jrpdAutoExpandMutedVid === currentVid) return;

        jrpdExpandPanelWithAutoCollapse();
    } catch (e) {
        console.warn("JRPD: auto expand failed", e);
    }
}

/**
 * Finish behavior: open/expand the panel and keep it open — cancel any
 * pending auto-collapse and latch suppression until the video changes
 * (reset in jrpdResetIdentDetection). Session-only: nothing is persisted.
 */
function jrpdOpenPanelAndStayOpen() {
    try {
        jrpdCancelAutoCollapse();
        jrpdAutoCollapseSuppressed = true;
        const panel = document.getElementById("jrpd-results-panel");
        if (!panel) return;
        if (!isResultsPanelVisible()) openResultsPanel(false);
        if (resultsPanelCollapsed) setResultsPanelCollapsed(false, false);
        jrpdAutoExpandActive = false;
    } catch (e) {
        console.warn("JRPD: open panel on finish failed", e);
    }
}

/**
 * Height to write to prefs. While collapsed the measured panel height is only
 * the header + action bar, so the remembered expanded height is used instead
 * (a normal expand must not restore a compact panel).
 */
function jrpdPanelPersistHeight(panel) {
    if (resultsPanelCollapsed) {
        const h = parseInt(panel.dataset.expandedHeight, 10);
        return !isNaN(h) && h > 0 ? h : panel.offsetHeight;
    }
    // Prefer the CSS height: offsetHeight also counts the 1px border, which
    // otherwise makes the panel grow slightly on every save/reload.
    const h = parseInt(panel.style.height, 10);
    return !isNaN(h) && h > 0 ? h : panel.offsetHeight;
}

/**
 * Collapse the results panel to its title bar + action buttons, or expand it.
 * @param {boolean} collapsed - True for compact mode, false for the full panel.
 * @param {boolean} persist - Whether to save the state in prefs.
 */
function setResultsPanelCollapsed(collapsed, persist = true) {
    const panel = document.getElementById("jrpd-results-panel");
    if (!panel) return;
    collapsed = !!collapsed;

    if (collapsed && !resultsPanelCollapsed) {
        // Use the CSS height, not offsetHeight (which includes the border), so
        // repeated collapse/expand cycles don't grow the panel by 2px each time.
        const h = parseInt(panel.style.height, 10);
        if (!isNaN(h) && h > 0) {
            panel.dataset.expandedHeight = String(h);
        } else if (panel.offsetHeight > 0) {
            panel.dataset.expandedHeight = String(panel.offsetHeight);
        }
    }
    resultsPanelCollapsed = collapsed;

    const list = document.getElementById("jrpd-results-list");
    if (list) list.style.display = collapsed ? "none" : "";

    const secondary = panel.querySelector(".jrpd-secondary-controls");
    if (secondary) secondary.style.display = collapsed ? "none" : "flex";

    const toggleBtn = panel.querySelector(".jrpd-collapse-btn");
    if (toggleBtn) {
        toggleBtn.textContent = collapsed ? "▢" : "—";
        toggleBtn.title = collapsed ? "Expand results panel" : "Collapse panel (keeps Done/Quit + action buttons)";
    }

    if (collapsed) {
        panel.style.height = "auto";
        panel.style.minHeight = "0";
    } else {
        const saved = parseInt(panel.dataset.expandedHeight, 10);
        panel.style.height = (!isNaN(saved) && saved > 0 ? saved : 400) + "px";
        panel.style.minHeight = "200px";
    }

    // Vertical resize handles are meaningless while compact and could persist
    // the compact height as the panel's normal height.
    panel.querySelectorAll(".jrpd-resize-handle").forEach((h) => {
        const d = h.getAttribute("data-dir") || "";
        h.style.display = collapsed && /[ns]/.test(d) ? "none" : "";
    });

    if (persist) savePanelPrefs({ panelCollapsed: collapsed });
}

function toggleFlagMark(ts) {
    const row = document.querySelector(`[data-result-row][data-row-ts="${ts}"]`);
    const flagBtn = row ? row.querySelector(".flagBtn") : null;
    const want = !(typeof flaggedTimestamps !== "undefined" && flaggedTimestamps.has(ts));
    if (flagBtn) {
        flagBtn.disabled = true;
        flagBtn.textContent = "⏳";
        flagBtn.style.opacity = "1";
    }
    reviewFetch(getReviewServerUrl() + `/toggle_flag?ts=${encodeURIComponent(ts)}&flag=${want ? "1" : "0"}`)
    .then(r => {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
    })
    .then(res => {
        if (res.status === "ok") {
            const flagged = !!res.flagged;
            if (flagged) flaggedTimestamps.add(ts);
            else flaggedTimestamps.delete(ts);
            saveFlaggedTimestamps();
            updateFlagRowState(ts);
            showToast(flagged ? `${ts} flagged for manual fix` : `${ts} unflagged`, flagged ? "#f57f17" : "#2e7d32");
            reviewLastMtime = 0;
            fetchResultsFile();
        } else {
            if (flagBtn) flagBtn.disabled = false;
            updateFlagRowState(ts);
            showToast("Flag failed: " + (res.msg || "unknown error"), "#c62828");
        }
    })
    .catch(e => {
        console.error("JRPD: toggle_flag failed", e);
        if (flagBtn) flagBtn.disabled = false;
        updateFlagRowState(ts);
        showToast(`Flag failed for ${ts} — server may need restart`, "#c62828");
    });
}

/**
 * Clear the manual-review flag for a row that was just fixed
 * (song assigned, identified, or blanked). UI-only; the server
 * already dropped the file marker via the fix endpoint.
 * @param {string} ts - Timestamp of the fixed row
 */
function unflagRow(ts) {
    if (typeof flaggedTimestamps === "undefined") return;
    if (flaggedTimestamps.has(ts)) {
        flaggedTimestamps.delete(ts);
        saveFlaggedTimestamps();
        updateFlagRowState(ts);
    }
}

function updateFlagRowState(ts) {
    const list = document.getElementById("jrpd-results-list");
    if (!list) return;
    const row = list.querySelector(`[data-row-ts="${ts}"]`);
    if (!row) return;
    const isFlagged = flaggedTimestamps.has(ts);
    const flagBtn = row.querySelector(".flagBtn");
    if (flagBtn) {
        flagBtn.textContent = isFlagged ? "🚩" : "🏳️";
        flagBtn.style.opacity = isFlagged ? "1" : "0.45";
        flagBtn.style.background = isFlagged ? "#ffeb3b" : "transparent";
        flagBtn.title = isFlagged ? "Unflag (done)" : "Flag for manual fix";
    }
    let badge = row.querySelector(".flagBadge");
    if (isFlagged && !badge) {
        badge = document.createElement("span");
        badge.className = "flagBadge";
        badge.textContent = "🚩 CHECK";
        badge.style.cssText = "background: #ffeb3b; color: #000; font-weight: bold; padding: 1px 6px; border-radius: 3px; font-size: 10px; flex-shrink: 0; margin-left: auto; white-space: nowrap;";
        row.appendChild(badge);
    } else if (!isFlagged && badge) {
        badge.remove();
    }
}

function loadFlaggedTimestamps() {
    try {
        const raw = localStorage.getItem(PREFS_KEY);
        if (raw) {
            const prefs = JSON.parse(raw);
            if (prefs.flaggedTimestamps && Array.isArray(prefs.flaggedTimestamps)) {
                flaggedTimestamps = new Set(prefs.flaggedTimestamps);
            }
        }
    } catch (e) {}
}

function saveFlaggedTimestamps() {
    try {
        const prefs = loadPanelPrefs();
        prefs.flaggedTimestamps = Array.from(flaggedTimestamps);
        // Drop legacy heart marks if present
        if (prefs.heartMarkedTimestamps) delete prefs.heartMarkedTimestamps;
        localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    } catch (e) {
        console.error("JRPD: Failed to save flag marks:", e);
    }
}

/**
 * Show a raw text editor for a result row: edit the literal text stored on the
 * results.txt line (saved via /update_result, like other row-text fixes).
 * Saving also clears the row's 🚩 flag (explicit fix semantics, server-side).
 * @param {string} ts - Timestamp of the row
 * @param {string} currentText - Current row text (already flag-stripped)
 */
function showRawRowEditForm(ts, currentText) {
    if (!ts) return;

    const overlay = document.createElement("div");
    overlay.className = "jrpd-modal-overlay";
    overlay.style.cssText = "position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); z-index: 10000; display: flex; align-items: center; justify-content: center;";

    const modal = document.createElement("div");
    modal.style.cssText = "background: #2a2a3e; color: #eee; padding: 20px; border-radius: 10px; width: 640px; max-width: 90vw; max-height: 80vh; overflow-y: auto; box-shadow: 0 4px 24px rgba(0,0,0,0.8);";

    const title = document.createElement("h3");
    title.textContent = `RAW Edit Row: ${ts}`;
    title.style.marginTop = "0";
    title.style.color = "#82b1ff";
    modal.appendChild(title);

    // The literal text of the line in results.txt (timestamp + flag excluded)
    const textInput = document.createElement("textarea");
    textInput.rows = 3;
    textInput.value = currentText || "";
    textInput.placeholder = "Row text as written on results.txt";
    textInput.style.cssText = "width: 100%; box-sizing: border-box; padding: 6px; background: #333; color: white; border: 1px solid #444; border-radius: 4px; font-size: 12px; resize: vertical;";
    modal.appendChild(textInput);

    const hint = document.createElement("div");
    hint.style.cssText = "color: #888; font-size: 11px; margin-top: 4px;";
    hint.textContent = "Writes exactly this text to the results.txt line. If the row was 🚩 flagged, the flag is cleared (treated as a manual fix).";
    modal.appendChild(hint);

    const buttonsDiv = document.createElement("div");
    buttonsDiv.style.cssText = "display: flex; gap: 10px; justify-content: flex-end; margin-top: 14px;";

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "Cancel";
    cancelBtn.style.cssText = "padding: 8px 16px; background: #757575; color: white; border: none; border-radius: 4px; cursor: pointer;";
    cancelBtn.onclick = () => overlay.remove();

    const saveBtn = document.createElement("button");
    saveBtn.textContent = "Save";
    saveBtn.style.cssText = "padding: 8px 16px; background: #2e7d32; color: white; border: none; border-radius: 4px; cursor: pointer; font-weight: bold;";
    saveBtn.onclick = () => {
        const newText = (textInput.value || "").replace(/\r?\n/g, " ").trim();
        reviewFetch(getReviewServerUrl() + `/update_result?ts=${encodeURIComponent(ts)}&song=${encodeURIComponent(newText)}&old_song=${encodeURIComponent(currentText || "")}`)
        .then(r => r.json())
        .then(res => {
            overlay.remove();
            if (res.replaced) {
                showToast(`${ts} raw text saved`, "#2e7d32");
                reviewLastMtime = 0;
                fetchResultsFile();
            } else {
                showToast("Raw edit failed — timestamp not found", "#c62828");
            }
        })
        .catch(e => {
            console.error("JRPD: raw row edit failed", e);
            showToast("Raw edit failed", "#c62828");
            overlay.remove();
        });
    };

    buttonsDiv.appendChild(cancelBtn);
    buttonsDiv.appendChild(saveBtn);
    modal.appendChild(buttonsDiv);

    // Ctrl+Enter saves, Escape cancels
    overlay.addEventListener("keydown", (e) => {
        if (e.key === "Escape") { e.stopPropagation(); overlay.remove(); }
        else if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); saveBtn.click(); }
    });

    overlay.appendChild(modal);
    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay);
    textInput.focus();
}

/**
 * Build the RAW edit button for a resolved results row.
 * Shared by the row builder and the incremental row updater.
 * @param {string} ts - Timestamp of the row
 * @param {string} songText - Current row text (used as the editor's initial value)
 * @returns {HTMLElement} The raw edit button
 */
function createRawEditButton(ts, songText) {
    const rawBtn = document.createElement("button");
    rawBtn.textContent = "RAW";
    rawBtn.setAttribute("data-raw-edit", "1");
    rawBtn.title = "Edit the raw text of this row as stored on results.txt";
    rawBtn.style.cssText = "padding: 2px 4px; background: #444; color: #ccc; border: none; border-radius: 3px; cursor: pointer; font-size: 9px; flex-shrink: 0;";
    rawBtn.onmouseenter = () => { rawBtn.style.background = "#555"; };
    rawBtn.onmouseleave = () => { rawBtn.style.background = "#444"; };
    rawBtn.onclick = (e) => {
        e.stopPropagation();
        showRawRowEditForm(ts, songText);
    };
    return rawBtn;
}

/**
 * Clear a result row (leave it blank) via the server.
 * @param {string} ts - Timestamp of the row to blank
 */
function clearResultRow(ts) {
    let oldSong = "";
    const row = document.querySelector(`[data-result-row][data-row-ts="${ts}"]`);
    if (row) {
        const songSpan = row.querySelector(".songContainer span[title]");
        if (songSpan) oldSong = songSpan.title || songSpan.textContent.trim();
    }
    reviewFetch(getReviewServerUrl() + `/update_result?ts=${encodeURIComponent(ts)}&song=&old_song=${encodeURIComponent(oldSong)}`)
    .then(r => r.json())
    .then(res => {
        if (res.replaced) {
            unflagRow(ts);
            showToast(`${ts} cleared (blank)`, "#ff9800");
            reviewLastMtime = 0;
            fetchResultsFile();
        } else {
            showToast("Clear failed — timestamp not found", "#c62828");
        }
    })
    .catch(e => {
        console.error("JRPD: clear row failed", e);
        showToast("Clear failed", "#c62828");
    });
}

/**
 * Delete an entire result row via the server, timestamp included
 * (unlike clearResultRow, which only blanks the song).
 * No confirmation: the click is the decision (re-mark with "A" to undo).
 * If a re-identify job is running for this row it is cancelled first, so
 * a late job result cannot resurrect the row.
 * @param {string} ts - Timestamp of the row to delete
 */
function deleteResultRow(ts) {
    if (typeof identifyJobsByTs !== "undefined" && identifyJobsByTs[ts]) {
        cancelIdentifyJob(ts);
        // "pending" (start request still in flight) is not cancellable
        // server-side yet; dropping the registry entry makes the start
        // handler cancel the freshly created job instead of polling it.
        delete identifyJobsByTs[ts];
        refreshAcrButtons();
    }
    reviewFetch(getReviewServerUrl() + `/delete_result?ts=${encodeURIComponent(ts)}`)
    .then(r => r.json())
    .then(res => {
        if (res.deleted) {
            unflagRow(ts);
            if (typeof jrpdRowSources !== "undefined" && jrpdRowSources) delete jrpdRowSources[ts];
            if (typeof jrpdRowEnds !== "undefined" && jrpdRowEnds) delete jrpdRowEnds[ts];
            if (typeof reviewSelectedTs !== "undefined" && reviewSelectedTs === ts) {
                reviewSelectedTs = null;
            }
            // Remove the DOM row immediately (the full re-render below can
            // be deferred while the pointer hovers the list).
            if (typeof removeOptimisticResultRow === "function") removeOptimisticResultRow(ts);
            showToast(`${ts} row deleted`, "#c62828");
            reviewLastMtime = 0;
            fetchResultsFile();
        } else {
            showToast("Delete failed — timestamp not found", "#c62828");
        }
    })
    .catch(e => {
        console.error("JRPD: delete row failed", e);
        showToast("Delete failed", "#c62828");
    });
}

// ---- Background re-identify jobs (one at a time) ----
// ts -> jobId while a job runs. The slot is occupied as "pending" the
// moment a start request is fired, so a re-rendered row can never
// double-start a job.
const identifyJobsByTs = {};

/**
 * Ts of the row whose re-identify job is currently running, or null.
 * The registry holds at most one entry (one job at a time).
 * @returns {string|null}
 */
function identifyActiveJobTs() {
    for (const ts in identifyJobsByTs) return ts;
    return null;
}

/**
 * Render a re-identify button's state from the job registry: the running
 * row's button is busy ⏳ and clicking it cancels the job, every other
 * row's button is disabled until the job ends (one job at a time).
 * @param {HTMLElement} btn - The .acrBtn button (must carry data-acr-ts)
 * @param {string} ts - Timestamp of the row the button belongs to
 */
function applyAcrBtnState(btn, ts) {
    const activeTs = identifyActiveJobTs();
    if (activeTs === ts) {
        btn.dataset.busy = "1";
        btn.textContent = "⏳";
        btn.title = `Cancel re-identify (${ts})`;
        btn.style.opacity = "1";
        btn.disabled = false; // clickable = cancel
    } else if (activeTs) {
        btn.dataset.busy = "";
        btn.textContent = "🔍";
        btn.title = `Wait for ${activeTs} to finish`;
        btn.style.opacity = "0.7";
        btn.disabled = true;
    } else {
        btn.dataset.busy = "";
        btn.textContent = "🔍";
        btn.title = `Re-identify ${ts} (reuse cached answers, ask only missing engines)`;
        btn.style.opacity = "0.7";
        btn.disabled = false;
    }
}

/**
 * Re-apply the registry state to every live re-identify button. Rows may
 * be re-rendered while a job runs (auto-detect poll), so job start/end
 * must refresh buttons instead of trusting one captured element.
 */
function refreshAcrButtons() {
    document.querySelectorAll(".acrBtn[data-acr-ts]").forEach(btn => {
        applyAcrBtnState(btn, btn.getAttribute("data-acr-ts"));
    });
}

/**
 * Re-identify a result row with all 4 engines (Shazam + NetEase + AHA + ACRCloud).
 * The job runs in the background — no blocking panel; the page (and the
 * video) stay fully usable. When the job finishes, the video is paused
 * and the results modal pops up (pollIdentifyAllJob). Uses the server's
 * local audio file; nothing is written until the user chooses a result
 * (applied via /update_result).
 * @param {string} ts - Timestamp of the row to identify
 * @param {HTMLElement} [btn] - The button element (busy while the job runs)
 * @param {boolean} [fresh] - Ignore cached answers and ask all engines again
 */
function identifyRowWithAll(ts, btn, fresh = false) {
    if (!ts) return;
    // One job at a time; also blocks a second start while the first
    // request is still in flight ("pending" occupies the registry slot).
    if (identifyActiveJobTs()) return;
    identifyJobsByTs[ts] = "pending";
    refreshAcrButtons();
    showToast(fresh ? `Fresh scan of ${ts} starting…` : `Checking next engine for ${ts}…`, "#1565c0");
    const freshParam = fresh ? "&fresh=1" : "";
    const orderParam = "&order=" + encodeURIComponent(jrpdGetEngineOrder().join(","));
    reviewFetch(getReviewServerUrl() + `/identify_all_start?ts=${encodeURIComponent(ts)}${freshParam}${orderParam}`)
    .then(r => {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
    })
    .then(res => {
        if (res.status === "busy") {
            showToast(res.msg || "Identification busy — try again shortly", "#f57c00");
            delete identifyJobsByTs[ts];
            refreshAcrButtons();
            return;
        }
        if (res.status === "ok" && res.job) {
            if (identifyJobsByTs[ts] !== "pending") {
                // Cancelled while the start request was in flight —
                // also cancel the freshly created server job.
                reviewFetch(getReviewServerUrl() + `/identify_all_cancel?job=${encodeURIComponent(res.job)}`).catch(() => {});
                return;
            }
            identifyJobsByTs[ts] = res.job;
            if (res.engine) showToast(`${jrpdEngineLabel(res.engine)} running for ${ts}…`, "#1565c0");
            pollIdentifyAllJob(ts, res.job);
        } else {
            showToast("Identify failed: " + (res.msg || "unknown error"), "#c62828");
            delete identifyJobsByTs[ts];
            refreshAcrButtons();
        }
    })
    .catch(e => {
        console.error("JRPD: identify_all_start failed", e);
        const msg = String((e && e.message) || e);
        if (msg.includes("404")) {
            showToast("identify_all endpoint missing — restart python server", "#c62828");
        } else {
            showToast(`Identify failed for ${ts}`, "#c62828");
        }
        delete identifyJobsByTs[ts];
        refreshAcrButtons();
    });
}

/**
 * Poll a background /identify_all job with no UI — the page stays fully
 * usable while it runs. When the job finishes, the video is paused and
 * the results modal pops up (the only moment the video pauses); errors
 * and cancellations only toast. Cancellation goes through the busy row
 * button (cancelIdentifyJob): once the registry no longer holds this
 * jobId, polling stops silently.
 * @param {string} ts - Timestamp of the row
 * @param {string} jobId - Job id from /identify_all_start
 */
function pollIdentifyAllJob(ts, jobId) {
    let finished = false;
    let failures = 0; // consecutive failed polls before giving up (6 x 500ms)

    const end = () => {
        if (finished) return;
        finished = true;
        clearInterval(timer);
        // Job is over (or gone): free the registry slot and re-render all
        // live buttons from it — covers a row button detached mid-job by
        // a results re-render.
        if (identifyJobsByTs[ts] === jobId) delete identifyJobsByTs[ts];
        refreshAcrButtons();
    };

    const timer = setInterval(() => {
        if (finished) return;
        if (identifyJobsByTs[ts] !== jobId) { end(); return; } // cancelled
        reviewFetch(getReviewServerUrl() + `/identify_all_job?job=${encodeURIComponent(jobId)}`)
        .then(r => {
            if (!r.ok) throw new Error("HTTP " + r.status);
            return r.json();
        })
        .then(js => {
            if (finished) return;
            if (js.status !== "ok") throw new Error(js.msg || "unknown job");
            failures = 0;
            if (js.job_error) {
                end();
                showToast("Identify failed: " + js.job_error, "#c62828");
            } else if (js.cancelled) {
                end(); // user cancelled — nothing left to show
            } else if (js.done && js.results) {
                end();
                // The one moment the video pauses: the results panel is up.
                jrpdPauseVideoForResults();
                showIdentifyAllModal(ts, js.results, !!js.from_cache, js.remaining_engines || []);
            } else if (js.done) {
                end();
                showToast("Identify failed: no results", "#c62828");
            }
        })
        .catch(e => {
            failures++;
            // Tolerate transient blips; give up after ~3s of them.
            if (failures >= 6) {
                end();
                console.error("JRPD: identify_all_job poll failed", e);
                showToast(`Identify failed for ${ts}`, "#c62828");
            }
        });
    }, 500);
}

/**
 * Pause the page video so the re-identify results modal can be reviewed
 * with the video frozen. Only called on the final results path — errors
 * and cancellations never pause.
 */
function jrpdPauseVideoForResults() {
    try {
        const video = document.querySelector('video.html5-main-video') || document.querySelector('video');
        if (video && !video.paused) video.pause();
    } catch (e) {
        console.error("JRPD: pause video for results failed", e);
    }
}

// Playback state around the result-row edit modal. Only one edit modal can be
// open at a time; the guard keeps a second open from overwriting the state.
const jrpdEditPlayback = {active: false, wasPlaying: false};

function jrpdGetReviewVideo() {
    return document.querySelector('video.html5-main-video') || document.querySelector('video');
}

/**
 * Sync the speed strip with the current video rate. Also (re)binds the
 * ratechange listener when the page swaps the video element, and clears a
 * stale override when moving to a different video. Safe before panel creation.
 */
function jrpdRefreshSpeedControls() {
    const video = jrpdGetReviewVideo();
    if (!video) return;

    if (jrpdSpeedVideoRef !== video) {
        jrpdSpeedVideoRef = video;
        jrpdSpeedRestoreRate = null;
        video.addEventListener("ratechange", jrpdRefreshSpeedControls);
    }

    const display = document.getElementById("jrpd-speed-display");
    if (display) display.textContent = Number(video.playbackRate).toFixed(2) + "×";

    const toggle = document.getElementById("jrpd-speed-reset-btn");
    if (toggle) {
        const active = jrpdSpeedRestoreRate !== null;
        toggle.style.background = active ? "#ef6c00" : "#0f3460";
        toggle.title = active
            ? `Restore ${Number(jrpdSpeedRestoreRate).toFixed(2)}× (click to leave 1.0×)`
            : "Force playback speed to 1.0× (click again to restore previous speed)";
    }
}

/** Force 1.0×, or restore the rate saved when the override was armed. */
function jrpdToggleSpeedOne() {
    const video = jrpdGetReviewVideo();
    if (!video) {
        showToast("No video found on this page", "#f44336");
        return;
    }
    if (jrpdSpeedRestoreRate !== null) {
        const saved = jrpdSpeedRestoreRate;
        jrpdSpeedRestoreRate = null;
        video.playbackRate = saved;
    } else {
        jrpdSpeedRestoreRate = video.playbackRate;
        video.playbackRate = 1.0;
    }
    jrpdRefreshSpeedControls();
}

/** Step speed by ±0.25 (clamped to 0.25–4.0); cancels a pending 1.0× override. */
function jrpdStepSpeed(delta) {
    const video = jrpdGetReviewVideo();
    if (!video) {
        showToast("No video found on this page", "#f44336");
        return;
    }
    let next = Math.round((video.playbackRate + delta) * 100) / 100;
    next = Math.max(JRPD_SPEED_MIN, Math.min(JRPD_SPEED_MAX, next));
    jrpdSpeedRestoreRate = null;
    video.playbackRate = next;
    jrpdRefreshSpeedControls();
}

/** Freeze the video while the result-row edit modal is open. */
function jrpdPauseVideoForEdit() {
    if (jrpdEditPlayback.active) return;
    jrpdEditPlayback.active = true;
    try {
        const video = jrpdGetReviewVideo();
        jrpdEditPlayback.wasPlaying = !!(video && !video.paused);
        if (jrpdEditPlayback.wasPlaying) video.pause();
    } catch (e) {
        console.error("JRPD: pause video for edit failed", e);
        jrpdEditPlayback.wasPlaying = false;
    }
}

/**
 * Restore playback after the edit modal closes (Save or Cancel).
 *
 * Only undo our own pause: if the video was already paused when the edit
 * button was clicked, leave it paused. Never start playback that we didn't
 * stop.
 */
function jrpdResumeVideoAfterEdit() {
    if (!jrpdEditPlayback.active) return;
    jrpdEditPlayback.active = false;
    const shouldPlay = jrpdEditPlayback.wasPlaying;
    jrpdEditPlayback.wasPlaying = false;
    if (!shouldPlay) return;
    try {
        const video = jrpdGetReviewVideo();
        if (video && video.paused) {
            const pending = video.play();
            // Autoplay policies can reject programmatic play(); don't let that
            // bubble into the save/cancel handler.
            if (pending && typeof pending.catch === "function") pending.catch(() => {});
        }
    } catch (e) {
        console.error("JRPD: resume video after edit failed", e);
    }
}

/**
 * Cancel a running background identify job (click on the busy ⏳ button).
 * @param {string} ts - Timestamp of the row whose job is running
 */
function cancelIdentifyJob(ts) {
    const jobId = identifyJobsByTs[ts];
    if (!jobId || jobId === "pending") return; // nothing cancellable yet
    reviewFetch(getReviewServerUrl() + `/identify_all_cancel?job=${encodeURIComponent(jobId)}`).catch(() => {});
    delete identifyJobsByTs[ts];
    showToast(`Re-identify cancelled (${ts})`, "#f57c00");
    refreshAcrButtons(); // also stops the poller via its registry check
}

/**
 * Apply a chosen engine result to a row via the server.
 * @param {string} ts - Timestamp of the row
 * @param {string} song - Resolved song display text to write
 * @param {string} source - Engine label (shazam/aha/acrcloud) for the toast
 * @param {HTMLElement} [overlay] - Modal overlay to close on success
 */
function applyIdentifyChoice(ts, song, source, overlay) {
    if (!ts || !song) return;
    let oldSong = "";
    const row = document.querySelector(`[data-result-row][data-row-ts="${ts}"]`);
    if (row) {
        const songSpan = row.querySelector(".songContainer span[title]");
        if (songSpan) oldSong = songSpan.title || songSpan.textContent.trim();
    }
    reviewFetch(getReviewServerUrl() + `/update_result?ts=${encodeURIComponent(ts)}&song=${encodeURIComponent(song)}&old_song=${encodeURIComponent(oldSong)}&source=${encodeURIComponent(source || "")}`)
    .then(r => r.json())
    .then(res => {
        if (res.replaced) {
            unflagRow(ts);
            try { jrpdSetLatestIdent(ts, true); } catch (e) {}
            // Suppress the auto-detection duplicate (poll will see the same resolved value)
            try { if (jrpdPrevResultsMap) jrpdPrevResultsMap[ts] = song; } catch (e) {}
            showToast(`${ts} set via ${source}`, "#2e7d32");
            if (overlay) overlay.remove();
            reviewLastMtime = 0;
            fetchResultsFile();
        } else {
            showToast("Apply failed — timestamp not found", "#c62828");
        }
    })
    .catch(e => {
        console.error("JRPD: apply identify choice failed", e);
        showToast("Apply failed", "#c62828");
    });
}

/**
 * Show the engine-ordering dialog: ↑/↓ buttons reorder the identification
 * engines. Changes apply immediately (saved to panel prefs and pushed to a
 * running server), affecting the auto pass for not-yet-processed rows, the
 * 🔍 one-engine-per-click order, and the re-identify modal card order.
 */
function showEngineOrderDialog() {
    try {
        document.querySelectorAll(".jrpd-engine-order-overlay").forEach(el => el.remove());

        const overlay = document.createElement("div");
        overlay.className = "jrpd-engine-order-overlay";
        overlay.style.cssText = "position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); z-index: 10001; display: flex; align-items: center; justify-content: center;";

        const modal = document.createElement("div");
        modal.style.cssText = "background: #1e1e30; color: #eee; padding: 18px 20px; border-radius: 10px; min-width: 340px; max-width: 92vw; box-shadow: 0 4px 24px rgba(0,0,0,0.8); font-size: 12px; line-height: 1.6;";

        const title = document.createElement("h3");
        title.style.cssText = "margin: 0 0 6px 0; color: #82b1ff; font-size: 14px;";
        title.textContent = "⚙ Engine ordering";
        modal.appendChild(title);

        const hint = document.createElement("div");
        hint.style.cssText = "color: #888; font-size: 11px; margin-bottom: 10px;";
        hint.textContent = "Engines are tried in this order — first match wins in the auto pass, and 🔍 re-identify asks one engine per click in this order. Changes save immediately.";
        modal.appendChild(hint);

        const list = document.createElement("div");
        modal.appendChild(list);

        const renderRows = () => {
            const order = jrpdGetEngineOrder();
            list.textContent = "";
            order.forEach((key, idx) => {
                const def = JRPD_ENGINE_DEFS.find(d => d.key === key);
                const row = document.createElement("div");
                row.style.cssText = `display: flex; align-items: center; gap: 8px; border: 1px solid ${def.color}; border-radius: 8px; padding: 8px 10px; margin-bottom: 8px; background: #23233a;`;

                const pos = document.createElement("span");
                pos.textContent = `${idx + 1}.`;
                pos.style.cssText = "color: #888; min-width: 18px; text-align: right;";
                row.appendChild(pos);

                const name = document.createElement("span");
                name.textContent = `${def.emoji} ${def.label}`;
                name.style.cssText = `font-weight: bold; color: ${def.color}; flex: 1;`;
                row.appendChild(name);

                const move = (dir) => {
                    const next = jrpdGetEngineOrder();
                    const other = idx + dir;
                    if (other < 0 || other >= next.length) return;
                    [next[idx], next[other]] = [next[other], next[idx]];
                    const saved = jrpdSetEngineOrder(next);
                    renderRows();
                    showToast(`Engine order: ${saved.map(k => jrpdEngineLabel(k)).join(" → ")}`, "#1565c0");
                };
                [["↑", -1, "Move earlier"], ["↓", 1, "Move later"]].forEach(([text, dir, verb]) => {
                    const btn = document.createElement("button");
                    btn.textContent = text;
                    btn.title = `${verb} (${def.label})`;
                    btn.disabled = (dir < 0 && idx === 0) || (dir > 0 && idx === order.length - 1);
                    btn.style.cssText = `padding: 3px 10px; background: ${btn.disabled ? "#444" : "#0f3460"}; color: ${btn.disabled ? "#888" : "white"}; border: none; border-radius: 4px; cursor: ${btn.disabled ? "not-allowed" : "pointer"}; font-weight: bold;`;
                    btn.onclick = () => move(dir);
                    row.appendChild(btn);
                });

                list.appendChild(row);
            });
        };
        renderRows();

        const footBar = document.createElement("div");
        footBar.style.cssText = "display: flex; gap: 8px; justify-content: flex-end; margin-top: 4px;";
        const resetBtn = document.createElement("button");
        resetBtn.textContent = "Reset to default";
        resetBtn.title = `Default order: ${JRPD_DEFAULT_ENGINE_ORDER.map(k => jrpdEngineLabel(k)).join(" → ")}`;
        resetBtn.style.cssText = "padding: 6px 14px; background: #0f3460; color: white; border: none; border-radius: 4px; cursor: pointer;";
        resetBtn.onclick = () => {
            jrpdSetEngineOrder(JRPD_DEFAULT_ENGINE_ORDER.slice());
            renderRows();
            showToast("Engine order reset to default", "#1565c0");
        };
        footBar.appendChild(resetBtn);
        const closeBtn = document.createElement("button");
        closeBtn.textContent = "Close";
        closeBtn.style.cssText = "padding: 6px 14px; background: #555; color: white; border: none; border-radius: 4px; cursor: pointer;";
        closeBtn.onclick = () => overlay.remove();
        footBar.appendChild(closeBtn);
        modal.appendChild(footBar);

        overlay.appendChild(modal);
        overlay.addEventListener("mousedown", (e) => { if (e.target === overlay) overlay.remove(); });
        (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay);
    } catch (e) {
        console.error("JRPD: showEngineOrderDialog failed", e);
    }
}

/**
 * Show a modal with the 4 engine results for a row.
 * Each engine card shows its DB-resolved song (if any) plus the raw
 * recognition, and a "Use this" button to apply that engine's song.
 * @param {string} ts - Timestamp of the row
 * @param {Object} results - {shazam, ncm, aha, acrcloud} payloads; null = not tried yet
 * @param {boolean} [fromCache] - Answers came from this session's cache
 * @param {string[]} [remainingEngines] - Engines still untried, in pipeline order
 */
function showIdentifyAllModal(ts, results, fromCache = false, remainingEngines = []) {
    try {
        document.querySelectorAll(".jrpd-identall-modal-overlay").forEach(el => el.remove());
        const order = jrpdGetEngineOrder().map(key => {
            const def = JRPD_ENGINE_DEFS.find(d => d.key === key);
            return [def.key, `${def.emoji} ${def.label}`, def.color];
        });
        const overlay = document.createElement("div");
        overlay.className = "jrpd-identall-modal-overlay";
        overlay.style.cssText = "position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); z-index: 10001; display: flex; align-items: center; justify-content: center;";

        const modal = document.createElement("div");
        modal.style.cssText = "background: #1e1e30; color: #eee; padding: 18px 20px; border-radius: 10px; min-width: 420px; max-width: 600px; max-height: 84vh; overflow-y: auto; box-shadow: 0 4px 24px rgba(0,0,0,0.8); font-size: 12px; line-height: 1.6;";

        const title = document.createElement("h3");
        title.style.cssText = "margin: 0 0 10px 0; color: #82b1ff; font-size: 14px;";
        title.textContent = fromCache
            ? `🔍 Re-identify — ${ts} (cached — no engine calls)`
            : `🔍 Re-identify — ${ts} (pick one)`;
        modal.appendChild(title);

        order.forEach(([key, label, color]) => {
            const rawCard = results ? results[key] : undefined;
            const notTried = rawCard == null; // engine hasn't been asked yet
            const r = rawCard || {};
            const card = document.createElement("div");
            card.style.cssText = `border: 1px solid ${color}; border-radius: 8px; padding: 10px 12px; margin-bottom: 10px; background: #23233a;`;

            const head = document.createElement("div");
            head.style.cssText = `font-weight: bold; font-size: 13px; color: ${color}; margin-bottom: 4px; display: flex; justify-content: space-between; align-items: center; gap: 8px;`;
            const nameSpan = document.createElement("span");
            nameSpan.textContent = label;
            head.appendChild(nameSpan);
            const badge = document.createElement("span");
            if (notTried) {
                badge.textContent = "⏳ not tried";
                badge.style.cssText = "font-size: 10px; color: #ccc; border: 1px dashed #666; border-radius: 3px; padding: 1px 6px;";
            } else if (r.disabled) {
                badge.textContent = "disabled";
                badge.style.cssText = "font-size: 10px; color: #888; border: 1px solid #555; border-radius: 3px; padding: 1px 6px;";
            } else if (r.song) {
                badge.textContent = `match (w${r.window || "?"})`;
                badge.style.cssText = "font-size: 10px; color: #fff; background: #2e7d32; border-radius: 3px; padding: 1px 6px;";
            } else if (r.blocked === "cooldown") {
                badge.textContent = "⏸ skipped (cooldown)";
                badge.style.cssText = "font-size: 10px; color: #000; background: #ffcc80; border-radius: 3px; padding: 1px 6px;";
            } else if (r.blocked === "rate_limited") {
                badge.textContent = "⏸ rate-limited (429)";
                badge.style.cssText = "font-size: 10px; color: #000; background: #ffb74d; border-radius: 3px; padding: 1px 6px;";
            } else if (r.blocked === "quota_exceeded") {
                badge.textContent = "⛔ quota exceeded (3003)";
                badge.style.cssText = "font-size: 10px; color: #fff; background: #e57373; border-radius: 3px; padding: 1px 6px;";
            } else if (r.raw_title || (r.detail && (r.detail.title || r.detail.artist))) {
                badge.textContent = "raw only (no DB match)";
                badge.style.cssText = "font-size: 10px; color: #000; background: #ffb74d; border-radius: 3px; padding: 1px 6px;";
            } else {
                badge.textContent = "no match";
                badge.style.cssText = "font-size: 10px; color: #ccc; border: 1px solid #555; border-radius: 3px; padding: 1px 6px;";
            }
            head.appendChild(badge);
            card.appendChild(head);

            const songLine = document.createElement("div");
            songLine.style.cssText = "font-weight: bold; color: #fff; margin-bottom: 2px; user-select: text;";
            songLine.textContent = r.song
                || (notTried ? "(not tried yet)"
                    : r.blocked === "cooldown" ? "(skipped — engine cooling down this session)"
                    : r.blocked === "rate_limited" ? "(rate-limited — endpoint returned 429, not queried)"
                    : r.blocked === "quota_exceeded" ? "(quota exceeded — ACRCloud: requests limit exceeded)"
                    : "(no database match)");
            if (!r.song) songLine.style.color = "#888";
            card.appendChild(songLine);

            const rawTitle = r.raw_title || (r.detail && r.detail.title) || "?";
            const rawArtist = r.raw_artist || (r.detail && r.detail.artist) || "?";
            const rawLine = document.createElement("div");
            rawLine.style.cssText = "color: #aaa; margin-bottom: 4px; user-select: text;";
            rawLine.textContent = notTried ? "—" : `raw: ${rawTitle} - ${rawArtist}`;
            card.appendChild(rawLine);

            const d = r.detail || {};
            const extras = [];
            if (d.album) extras.push(`album: ${d.album}`);
            if (d.score != null) extras.push(`score: ${d.score}`);
            if (d.release_date) extras.push(`release: ${d.release_date}`);
            if (d.play_offset_ms != null) extras.push(`offset: ${d.play_offset_ms}ms`);
            if (extras.length) {
                const exLine = document.createElement("div");
                exLine.style.cssText = "color: #888; font-size: 11px; margin-bottom: 6px; user-select: text;";
                exLine.textContent = extras.join(" · ");
                card.appendChild(exLine);
            }

            const btnBar = document.createElement("div");
            btnBar.style.cssText = "display: flex; gap: 8px; justify-content: flex-end; margin-top: 6px;";

            const copyBtn = document.createElement("button");
            copyBtn.textContent = "📋 Copy";
            copyBtn.disabled = notTried;
            copyBtn.style.cssText = `padding: 5px 12px; background: ${notTried ? "#444" : "#0f3460"}; color: ${notTried ? "#888" : "white"}; border: none; border-radius: 4px; cursor: ${notTried ? "not-allowed" : "pointer"};`;
            copyBtn.onclick = () => {
                const lines = [
                    r.song ? `Song: ${r.song}` : null,
                    `Raw: ${rawTitle} - ${rawArtist}`,
                    d.album ? `Album: ${d.album}` : null,
                    d.release_date ? `Release: ${d.release_date}` : null,
                    d.score != null ? `Score: ${d.score}` : null,
                ].filter(Boolean).join("\n");
                try {
                    navigator.clipboard.writeText(lines || `${rawTitle} - ${rawArtist}`).then(() => showToast(`${label} copied`, "#2e7d32"));
                } catch (e) {
                    console.warn("JRPD: copy failed", e);
                }
            };
            btnBar.appendChild(copyBtn);

            const useBtn = document.createElement("button");
            useBtn.textContent = r.song ? `✅ Use this (${key})` : "✅ Use this";
            useBtn.title = r.song ? `Write "${r.song}" to ${ts}` : "No database match to apply";
            useBtn.disabled = !r.song;
            useBtn.style.cssText = `padding: 5px 12px; background: ${r.song ? "#2e7d32" : "#444"}; color: ${r.song ? "white" : "#888"}; border: none; border-radius: 4px; cursor: ${r.song ? "pointer" : "not-allowed"}; font-weight: bold;`;
            if (r.song) {
                useBtn.onclick = () => applyIdentifyChoice(ts, r.song, key, overlay);
            }
            btnBar.appendChild(useBtn);
            card.appendChild(btnBar);

            modal.appendChild(card);
        });

        const hint = document.createElement("div");
        hint.style.cssText = "color: #888; font-size: 11px; margin-bottom: 10px;";
        hint.textContent = fromCache
            ? "All engines already tried this session — no calls were made. Use “Rescan” for fresh results. Nothing is written until you press “Use this”."
            : `One engine per click: ${jrpdGetEngineOrder().map(k => jrpdEngineLabel(k)).join(" → ")}. “Try next” runs the next untried engine in the background. Nothing is written until you press “Use this”.`;
        modal.appendChild(hint);

        const footBar = document.createElement("div");
        footBar.style.cssText = "display: flex; gap: 8px; justify-content: flex-end;";
        if (remainingEngines && remainingEngines.length) {
            const nextKey = remainingEngines[0];
            const nextBtn = document.createElement("button");
            nextBtn.textContent = `⏭ Try next: ${jrpdEngineLabel(nextKey)}`;
            nextBtn.title = `Run ${jrpdEngineLabel(nextKey)} in the background, then show all results`;
            nextBtn.style.cssText = "padding: 6px 14px; background: #6a1b9a; color: white; border: none; border-radius: 4px; cursor: pointer; font-weight: bold;";
            nextBtn.onclick = () => {
                overlay.remove();
                identifyRowWithAll(ts);
            };
            footBar.appendChild(nextBtn);
        }
        const rescanBtn = document.createElement("button");
        rescanBtn.textContent = "🔄 Rescan";
        rescanBtn.title = "Ask Shazam + AHA + ACRCloud again, ignoring cached answers";
        rescanBtn.style.cssText = "padding: 6px 14px; background: #0f3460; color: white; border: none; border-radius: 4px; cursor: pointer;";
        rescanBtn.onclick = () => {
            overlay.remove();
            identifyRowWithAll(ts, null, true);
        };
        footBar.appendChild(rescanBtn);
        const closeBtn = document.createElement("button");
        closeBtn.textContent = "Close";
        closeBtn.style.cssText = "padding: 6px 14px; background: #555; color: white; border: none; border-radius: 4px; cursor: pointer;";
        closeBtn.onclick = () => overlay.remove();
        footBar.appendChild(closeBtn);
        modal.appendChild(footBar);

        overlay.appendChild(modal);
        overlay.addEventListener("mousedown", (e) => { if (e.target === overlay) overlay.remove(); });
        (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay);
    } catch (e) {
        console.error("JRPD: showIdentifyAllModal failed", e);
    }
}

function savePanelPrefs(updates) {
    try {
        const prefs = loadPanelPrefs();
        Object.assign(prefs, updates);
        localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    } catch (e) {
        console.error("JRPD: Failed to save prefs:", e);
    }
}

/**
 * Persist panel geometry, except while half-screen mode is active. That mode
 * is temporary: its 50vw/75vh geometry must never overwrite the user's
 * saved size/position (ResizeObserver, drag and resize all funnel here).
 */
function jrpdSavePanelGeometry(updates) {
    if (jrpdHalfScreenActive) return;
    savePanelPrefs(updates);
}

/** Keep an open songs panel from overlapping the results panel. */
function jrpdRepositionSongsPanelIfOpen() {
    const songsPanel = document.getElementById("jrpd-unified-panel");
    if (!songsPanel || songsPanel.style.display === "none") return;
    if (typeof positionSongPanels === "function") positionSongPanels();
}

/** Apply a font size to the list and every rendered row. */
function jrpdSetReviewFontSize(size, persist = true) {
    size = parseInt(size, 10);
    if (isNaN(size)) return;
    reviewFontSize = size;
    const list = document.getElementById("jrpd-results-list");
    if (list) {
        list.style.fontSize = size + "px";
        // Rows carry their own inline font-size (set at creation time),
        // so the container change alone has no visible effect.
        list.querySelectorAll("[data-result-row]").forEach(row => {
            row.style.fontSize = size + "px";
        });
    }
    const select = document.getElementById("jrpd-font-size-select");
    if (select && select.value !== String(size)) select.value = String(size);
    if (persist && !jrpdHalfScreenActive) savePanelPrefs({ fontSize: size });
}

/** Reflect the half-screen toggle state on its header button. */
function jrpdRefreshHalfScreenButton(btn) {
    const button = btn || document.getElementById("jrpd-halfscreen-btn");
    if (!button) return;
    button.textContent = jrpdHalfScreenActive ? "◨" : "◧";
    button.title = jrpdHalfScreenActive
        ? "Restore previous panel size, position and font"
        : "Expand panel to the right half, 75% height (font 20)";
    button.style.background = jrpdHalfScreenActive ? "#ef6c00" : "#0f3460";
}

/**
 * Toggle a temporary "right half" layout: panel pinned to the right half of
 * the viewport (50vw wide, 75vh tall, anchored top-right) at font 20. The
 * second click restores size, position, font and collapse state exactly as
 * they were when the mode was entered.
 */
function jrpdToggleHalfScreen() {
    const panel = document.getElementById("jrpd-results-panel");
    if (!panel) return;
    const btn = document.getElementById("jrpd-halfscreen-btn");

    if (!jrpdHalfScreenActive) {
        jrpdHalfScreenSnapshot = {
            width: panel.style.width,
            height: panel.style.height,
            left: panel.style.left,
            top: panel.style.top,
            right: panel.style.right,
            bottom: panel.style.bottom,
            expandedHeight: panel.dataset.expandedHeight,
            fontSize: reviewFontSize,
            collapsed: resultsPanelCollapsed
        };
        jrpdHalfScreenActive = true;
        jrpdCancelAutoCollapse();
        if (resultsPanelCollapsed) setResultsPanelCollapsed(false, false);

        panel.style.width = "50vw";
        panel.style.height = "75vh";
        panel.style.top = "0";
        panel.style.right = "0";
        panel.style.left = "auto";
        panel.style.bottom = "auto";

        jrpdSetReviewFontSize(20, false);
        const select = document.getElementById("jrpd-font-size-select");
        if (select) select.disabled = true;

        jrpdRefreshHalfScreenButton(btn);
        jrpdRepositionSongsPanelIfOpen();
        showToast("Panel expanded to the right half, 75% height (font 20)", "#ff9800");
        return;
    }

    const s = jrpdHalfScreenSnapshot;
    if (s) {
        // Collapse first (it rewrites height + dataset.expandedHeight), then
        // put back the captured expanded height and the inline geometry.
        setResultsPanelCollapsed(s.collapsed, false);
        if (s.expandedHeight != null) panel.dataset.expandedHeight = s.expandedHeight;
        else delete panel.dataset.expandedHeight;

        const geometry = {
            width: s.width, height: s.height, left: s.left,
            top: s.top, right: s.right, bottom: s.bottom
        };
        Object.keys(geometry).forEach(prop => {
            if (geometry[prop]) panel.style.setProperty(prop, geometry[prop]);
            else panel.style.removeProperty(prop);
        });
        jrpdSetReviewFontSize(s.fontSize, false);
    }
    jrpdHalfScreenActive = false;
    jrpdHalfScreenSnapshot = null;
    const select = document.getElementById("jrpd-font-size-select");
    if (select) select.disabled = false;
    jrpdRefreshHalfScreenButton(btn);
    jrpdRepositionSongsPanelIfOpen();
    showToast("Panel restored to previous size, position and font", "#2e7d32");
}

/**
 * Collect the current panel content as text lines ("ts song" per row).
 * Shared by the full-copy and chunked-copy buttons.
 * @returns {string[]} Lines in results.txt format
 */
function getResultsPanelLines() {
    const lines = [];
    const list = document.getElementById("jrpd-results-list");
    if (!list) return lines;
    list.querySelectorAll("[data-result-row]").forEach(row => {
        const tsSpan = row.querySelector("span.tsSpan");
        if (!tsSpan) return;
        const ts = (tsSpan.textContent || "").trim().replace(/\s+/g, " ");
        if (!ts) return;
        let content = "";

        const gapLabel = row.querySelector(".gapLabel");
        if (!gapLabel) {
            const songContainer = row.querySelector(".songContainer");
            if (songContainer) {
                const songSpan = songContainer.querySelector("span[title]");
                if (songSpan) {
                    const raw = (songSpan.title || songSpan.textContent || "").trim();
                    // Flatten any embedded newlines so one row always equals one line
                    content = (raw === "Processing..." ? "Processing..." : (songSpan.textContent || "").trim()).replace(/\r\n?/g, "\n").replace(/\n+/g, " ").replace(/\s+/g, " ").trim();
                } else {
                    const spans = songContainer.querySelectorAll("span");
                    for (const span of spans) {
                        if (!(span.textContent || "").includes('✏️')) {
                            content = (span.textContent || "").trim().replace(/\r\n?/g, "\n").replace(/\n+/g, " ").replace(/\s+/g, " ").trim();
                            break;
                        }
                    }
                }
            }
        }

        const rowTs = row.getAttribute("data-row-ts");
        const isFlagged = typeof flaggedTimestamps !== "undefined" && flaggedTimestamps.has(rowTs);
        // Suffix format matches results.txt so pasted lines re-parse correctly
        const flagSuffix = isFlagged ? " 🚩" : "";

        if (content && content !== "Processing...") {
            lines.push(`${ts} ${content}${flagSuffix}`.trim());
        } else {
            lines.push(`${ts}${flagSuffix}`.trim());
        }
    });
    // Drop any accidental blanks so join("\n") never yields "\n\n"
    return lines.map(l => String(l || "").replace(/\r\n?/g, "\n").trim()).filter(l => l.length > 0);
}

function createResultsPanel() {
    if (document.getElementById("jrpd-results-panel")) return;

    const prefs = loadPanelPrefs();
    const savedFontSize = parseInt(prefs.fontSize, 10);
    if (!isNaN(savedFontSize)) reviewFontSize = savedFontSize;
    loadFlaggedTimestamps();

    const panel = document.createElement("div");
    panel.id = "jrpd-results-panel";
    panel.style.cssText = "position: fixed; min-width: 280px; min-height: 200px; background: #1a1a2e; color: #eee; z-index: 9999; padding: 0; border-radius: 10px; box-shadow: 0 4px 24px rgba(0,0,0,0.6); display: none; flex-direction: column; font-family: Roboto, Arial, sans-serif; border: 1px solid #333; resize: none; overflow: hidden;";

    const savedWidth = prefs.width || 400;
    const savedHeight = prefs.height || 400;
    const savedLeft = prefs.left;
    const savedTop = prefs.top || 80;

    panel.style.width = savedWidth + "px";
    panel.style.height = savedHeight + "px";
    panel.dataset.expandedHeight = String(savedHeight);
    
    if (savedLeft != null) {
        panel.style.left = savedLeft + "px";
        panel.style.top = savedTop + "px";
        panel.style.right = "auto";
    } else {
        panel.style.top = "80px";
        panel.style.right = "20px";
    }

    // Header (draggable)
    const header = document.createElement("div");
    header.style.cssText = "font-weight: bold; padding: 8px 12px; border-bottom: 1px solid #333; display: flex; justify-content: space-between; align-items: center; background: #16213e; border-radius: 10px 10px 0 0; cursor: grab; user-select: none; flex-shrink: 0;";

    const title = document.createElement("span");
    title.textContent = "📋 Live Results & Review";
    title.style.fontSize = "13px";
    header.appendChild(title);

    const controlsGroup = document.createElement("div");
    controlsGroup.style.cssText = "display: flex; gap: 5px; align-items: center; flex-wrap: wrap; justify-content: flex-end;";

    // Collapse / expand toggle — stays visible in both states.
    const collapseBtn = document.createElement("button");
    collapseBtn.className = "jrpd-collapse-btn";
    collapseBtn.title = "Collapse panel (keeps Done/Quit + action buttons)";
    collapseBtn.textContent = "—";
    collapseBtn.style.cssText = "padding: 2px 6px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 13px;";
    collapseBtn.onclick = () => setResultsPanelCollapsed(!resultsPanelCollapsed);
    controlsGroup.appendChild(collapseBtn);

    // Auto expand/collapse on identification results — stays visible in both states.
    const autoToggleBtn = document.createElement("button");
    autoToggleBtn.className = "jrpd-auto-expand-btn";
    autoToggleBtn.style.cssText = "padding: 2px 6px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 13px;";
    autoToggleBtn.onclick = () => {
        const enabled = !jrpdAutoExpandEnabled();
        savePanelPrefs({ autoExpandOnIdent: enabled });
        if (enabled) {
            jrpdAutoExpandMutedVid = null; // turning the feature back on clears the per-video mute
        } else {
            jrpdCancelAutoCollapse();
        }
        updateAutoExpandToggleButton(autoToggleBtn);
        showToast(enabled ? "Auto-expand on identification: ON" : "Auto-expand on identification: OFF", enabled ? "#2e7d32" : "#ff9800");
    };
    updateAutoExpandToggleButton(autoToggleBtn);
    controlsGroup.appendChild(autoToggleBtn);

    // Half-screen toggle — temporarily pins the panel to the right half at font 20.
    const halfScreenBtn = document.createElement("button");
    halfScreenBtn.id = "jrpd-halfscreen-btn";
    halfScreenBtn.className = "jrpd-halfscreen-btn";
    halfScreenBtn.onclick = jrpdToggleHalfScreen;
    halfScreenBtn.style.cssText = "padding: 2px 6px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 13px;";
    jrpdRefreshHalfScreenButton(halfScreenBtn);
    controlsGroup.appendChild(halfScreenBtn);

    // Start button (visible only while the JRPD server is offline)
    const startBtn = document.createElement("button");
    startBtn.id = "jrpd-start-btn";
    startBtn.title = "Start the pipeline for this video (jrpd:// → opens a console window)";
    startBtn.style.cssText = "padding: 2px 8px; background: #2e7d32; color: white; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; font-weight: bold; display: none;";
    startBtn.textContent = "▶ Start";
    startBtn.onclick = jrpdStartClicked;
    controlsGroup.appendChild(startBtn);

    // These controls are hidden while the panel is collapsed. Done/Quit below
    // deliberately live outside this container so they stay clickable collapsed.
    const secondaryControls = document.createElement("div");
    secondaryControls.className = "jrpd-secondary-controls";
    secondaryControls.style.cssText = "display: flex; gap: 5px; align-items: center;";
    controlsGroup.appendChild(secondaryControls);

    // Font size dropdown
    const fontSelect = document.createElement("select");
    fontSelect.id = "jrpd-font-size-select";
    fontSelect.title = "Font size";
    fontSelect.style.cssText = "padding: 1px 2px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; font-size: 11px; cursor: pointer;";
    [8, 9, 10, 11, 12, 13, 14, 15, 16, 18, 20, 22, 24].forEach(sz => {
        const opt = document.createElement("option");
        opt.value = String(sz);
        opt.textContent = sz + "px";
        if (sz === reviewFontSize) opt.selected = true;
        fontSelect.appendChild(opt);
    });
    fontSelect.onchange = () => jrpdSetReviewFontSize(fontSelect.value, true);
    secondaryControls.appendChild(fontSelect);
    
    const copyBtn = document.createElement("button");
    copyBtn.textContent = "📋";
    copyBtn.title = "Copy results to clipboard";
    copyBtn.style.cssText = "padding: 2px 6px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 13px;";
    copyBtn.onclick = () => {
        const lines = getResultsPanelLines();
        if (!lines.length) return;

        const textToCopy = lines.join("\n").replace(/\r\n?/g, "\n").replace(/\n{2,}/g, "\n");
        navigator.clipboard.writeText(textToCopy).then(() => {
            showToast("Results copied to clipboard!", "#4caf50");
            if (isReviewMode) {
                isReviewMode = false;
                closeResultsPanel();
                reviewFetch(getReviewServerUrl() + "/close_review").catch(() => {});
            }
        }).catch(err => {
            console.error("JRPD: Failed to copy text: ", err);
            showToast("Failed to copy results", "#f44336");
        });
    };
    secondaryControls.appendChild(copyBtn);
    
    const reloadBtn = document.createElement("button");
    reloadBtn.textContent = "↻";
    reloadBtn.title = "Reload results.txt";
    reloadBtn.style.cssText = "padding: 2px 6px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 13px;";
    reloadBtn.onclick = () => { reviewLastMtime = 0; lastRenderedLinesJson = ""; fetchResultsFile({ forceFullRender: true }); };
    secondaryControls.appendChild(reloadBtn);

    const biliEditorSession = (typeof jrpdIsBilibiliSession !== "undefined" && jrpdIsBilibiliSession);
    const openEditorBtn = document.createElement("button");
    openEditorBtn.textContent = "📝";
    openEditorBtn.title = biliEditorSession
        ? "Open results.txt and bilibili_results.txt in Notepad++"
        : "Open results.txt in Notepad++";
    openEditorBtn.style.cssText = "padding: 2px 6px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 13px;";
    openEditorBtn.onclick = () => {
        reviewFetch(getReviewServerUrl() + "/open_editor")
            .then(() => showToast(biliEditorSession
                ? "Opened results files in editor" : "Opened results.txt in editor", "#1565c0"))
            .catch(() => showToast("Failed to open editor (server not reachable?)", "#f44336"));
    };
    secondaryControls.appendChild(openEditorBtn);

    const biliSourceBtn = document.createElement("button");
    biliSourceBtn.textContent = "📎 Source info";
    biliSourceBtn.title = "Append the Bilibili source metadata block to results.txt (once)";
    biliSourceBtn.style.cssText = "padding: 2px 6px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 11px;";
    biliSourceBtn.onclick = () => {
        reviewFetch(getReviewServerUrl() + "/append_bili_meta")
            .then(r => r.json())
            .then(data => {
                if (data.status === "ok" && data.added) {
                    showToast("Source info added to results.txt", "#2e7d32");
                    if (typeof fetchResultsFile === "function") fetchResultsFile({ forceFullRender: true });
                } else if (data.status === "ok") {
                    showToast("Source info already present", "#1565c0");
                } else {
                    showToast(data.msg || "Failed to add source info", "#f44336");
                }
            })
            .catch(() => showToast("Failed to reach server", "#f44336"));
    };
    secondaryControls.appendChild(biliSourceBtn);
    jrpdBiliSourceBtn = biliSourceBtn;
    updateBiliSourceButton();

    const doneBtn = document.createElement("button");
    doneBtn.textContent = "Done";
    doneBtn.title = "Save panel position and hide";
    doneBtn.style.cssText = "padding: 2px 8px; background: #2e7d32; color: white; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; font-weight: bold;";
    doneBtn.onclick = () => {
        jrpdSavePanelGeometry({ 
            width: panel.offsetWidth, 
            height: jrpdPanelPersistHeight(panel),
            left: panel.offsetLeft, 
            top: panel.offsetTop 
        });
        const wasReview = isReviewMode;
        isReviewMode = false;
        closeResultsPanel();
        if (wasReview) {
            reviewFetch(getReviewServerUrl() + "/review_done").catch(() => {});
        } else {
            showToast("Panel state saved", "#2e7d32");
        }
    };
    controlsGroup.appendChild(doneBtn);

    const quitBtn = document.createElement("button");
    quitBtn.textContent = "Quit";
    quitBtn.title = "Quit: stops the Python process, deletes local audio (results.txt / progress.json kept)";
    quitBtn.style.cssText = "padding: 2px 8px; background: #c62828; color: white; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; font-weight: bold;";
    quitBtn.onclick = () => {
        if (!confirm("Quit session and delete the local audio file?\n(results.txt, progress.json are kept)")) return;
        // Save panel position, then the same teardown as Done.
        jrpdSavePanelGeometry({
            width: panel.offsetWidth,
            height: jrpdPanelPersistHeight(panel),
            left: panel.offsetLeft,
            top: panel.offsetTop
        });
        isReviewMode = false;
        closeResultsPanel();
        reviewFetch(getReviewServerUrl() + "/quit_session")
            .then(() => showToast("Session quit — local audio deleted", "#c62828"))
            .catch(() => showToast("Quit failed (server not reachable?)", "#f44336"));
    };
    controlsGroup.appendChild(quitBtn);

    const closeBtn = document.createElement("button");
    closeBtn.textContent = "✕";
    closeBtn.title = "Hide panel (reopen anytime with 📋)";
    closeBtn.style.cssText = "padding: 2px 6px; background: #333; color: #ccc; border: none; border-radius: 3px; cursor: pointer; font-size: 11px;";
    closeBtn.onclick = () => closeResultsPanel();
    controlsGroup.appendChild(closeBtn);

    header.appendChild(controlsGroup);
    panel.appendChild(header);

    // Action toolbar (UNDO / MARK / FINISH) — mirrors the player control-bar
    // buttons so marking works even when the control bar is hidden.
    const actionBar = document.createElement("div");
    actionBar.className = "jrpd-results-action-bar";
    actionBar.style.cssText = "display: flex; gap: 6px; padding: 6px 10px; border-bottom: 1px solid #333; background: #16213e; flex-shrink: 0;";

    const mkActionBtn = (text, bgColor, onClick) => {
        const btn = document.createElement("button");
        btn.textContent = text;
        btn.style.cssText = `flex: 1; padding: 4px 10px; background: ${bgColor}; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; font-weight: bold;`;
        btn.onclick = () => { if (typeof onClick === "function") onClick(); };
        return btn;
    };

    actionBar.appendChild(mkActionBtn("UNDO",
        "#c62828", () => { if (typeof doUndo === "function") doUndo(); }));
    actionBar.appendChild(mkActionBtn("MARK",
        "#2e7d32", () => { if (typeof doMark === "function") doMark(); }));
    // END is the occasional-use sibling of MARK (optional per segment), so
    // it stays way smaller than the flex:1 UNDO/MARK/FINISH buttons.
    const endBtn = mkActionBtn("END",
        "#ef6c00", () => { if (typeof doEnd === "function") doEnd(); });
    endBtn.title = "Mark end of current gap (last MARK)";
    endBtn.style.flex = "0 0 auto";
    endBtn.style.padding = "4px 8px";
    actionBar.appendChild(endBtn);
    actionBar.appendChild(mkActionBtn("FINISH",
        "#6200ea", () => { if (typeof doFinish === "function") doFinish(); }));
    panel.appendChild(actionBar);

    // Playback speed strip — stays visible when the panel is collapsed, just
    // like the action bar above it.
    const speedBar = document.createElement("div");
    speedBar.className = "jrpd-speed-bar";
    speedBar.style.cssText = "display: flex; gap: 6px; padding: 6px 10px; border-bottom: 1px solid #333; background: #111a30; align-items: center; flex-shrink: 0;";

    const mkSpeedBtn = (id, text, title, onClick) => {
        const btn = document.createElement("button");
        btn.id = id;
        btn.textContent = text;
        btn.title = title;
        btn.style.cssText = "padding: 2px 8px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 11px; font-weight: bold;";
        btn.onclick = () => onClick();
        return btn;
    };

    const speedDisplay = document.createElement("span");
    speedDisplay.id = "jrpd-speed-display";
    speedDisplay.title = "Current playback speed";
    speedDisplay.style.cssText = "min-width: 48px; text-align: center; font-family: monospace; font-size: 12px; color: #82b1ff;";
    speedBar.appendChild(speedDisplay);

    speedBar.appendChild(mkSpeedBtn("jrpd-speed-reset-btn", "1.0×",
        "Force playback speed to 1.0× (click again to restore previous speed)",
        jrpdToggleSpeedOne));
    speedBar.appendChild(mkSpeedBtn("jrpd-speed-down-btn", "−",
        "Decrease speed by 0.25×", () => jrpdStepSpeed(-JRPD_SPEED_STEP)));
    speedBar.appendChild(mkSpeedBtn("jrpd-speed-up-btn", "+",
        "Increase speed by 0.25×", () => jrpdStepSpeed(JRPD_SPEED_STEP)));

    // Engine ordering — opens a dialog to reorder the identification engines.
    // Lives in this always-visible strip (like the speed controls) rather
    // than the collapsible secondary header controls.
    const engineOrderBtn = document.createElement("button");
    engineOrderBtn.id = "jrpd-engine-order-btn";
    engineOrderBtn.textContent = "⚙ Engine ordering";
    engineOrderBtn.title = "Reorder the identification engines (auto pass + 🔍 re-identify)";
    engineOrderBtn.style.cssText = "margin-left: auto; padding: 2px 8px; background: #0f3460; color: #eee; border: 1px solid #444; border-radius: 3px; cursor: pointer; font-size: 11px; font-weight: bold;";
    engineOrderBtn.onclick = showEngineOrderDialog;
    speedBar.appendChild(engineOrderBtn);

    panel.appendChild(speedBar);
    jrpdRefreshSpeedControls();

    // Drag logic
    let isDragging = false, dragOffX = 0, dragOffY = 0;
    header.addEventListener("mousedown", (e) => {
        if (e.target.tagName === "BUTTON" || e.target.tagName === "SELECT" || e.target.tagName === "OPTION") return;
        isDragging = true;
        dragOffX = e.clientX - panel.offsetLeft;
        dragOffY = e.clientY - panel.offsetTop;
        header.style.cursor = "grabbing";
        e.preventDefault();
    });
    document.addEventListener("mousemove", (e) => {
        if (!isDragging) return;
        panel.style.left = (e.clientX - dragOffX) + "px";
        panel.style.top = (e.clientY - dragOffY) + "px";
        panel.style.right = "auto";
    });
    document.addEventListener("mouseup", () => {
        if (isDragging) {
            isDragging = false;
            header.style.cursor = "grab";
            jrpdSavePanelGeometry({ left: panel.offsetLeft, top: panel.offsetTop });
        }
    });

    // Resize detection
    let resizeTimer = null;
    if (typeof ResizeObserver !== "undefined") {
        new ResizeObserver(() => {
            // A collapsed panel changes height only because of the collapse;
            // don't let that compact height become the saved normal height.
            // Half-screen geometry is temporary and likewise never saved.
            if (jrpdHalfScreenActive || resultsPanelCollapsed) return;
            if (resizeTimer) clearTimeout(resizeTimer);
            resizeTimer = setTimeout(() => {
                if (jrpdHalfScreenActive || resultsPanelCollapsed) return;
                const w = panel.offsetWidth;
                const h = jrpdPanelPersistHeight(panel);
                if (w > 0 && h > 0) jrpdSavePanelGeometry({ width: w, height: h });
            }, 500);
        }).observe(panel);
    }

    // List Container
    const list = document.createElement("div");
    list.id = "jrpd-results-list";
    list.style.cssText = "overflow-y: auto; flex-grow: 1; padding: 8px 10px; font-size: " + reviewFontSize + "px;";
    panel.appendChild(list);

    // If a full rebuild was deferred while the pointer was over the list
    // (to avoid eating an in-flight click), flush it once the pointer leaves.
    list.addEventListener("mouseleave", () => {
        if (typeof jrpdFlushPendingRerender === "function") jrpdFlushPendingRerender(true);
    });

    // Track a press physically in flight anywhere in the list (mousedown..
    // mouseup). Capture phase so a child's stopPropagation can't hide it;
    // window-level release handles the pointer leaving mid-press.
    const jrpdMarkListPointerDown = (e) => { jrpdListPointerDown = true; };
    const jrpdMarkListPointerUp = () => { jrpdListPointerDown = false; };
    list.addEventListener("pointerdown", jrpdMarkListPointerDown, true);
    window.addEventListener("pointerup", jrpdMarkListPointerUp, true);
    window.addEventListener("pointercancel", jrpdMarkListPointerUp, true);

    // Make panel available during marking by default (unless explicitly closed)
    const isVisibleByDefault = prefs.panelVisible !== false;
    panel.style.display = isVisibleByDefault ? "flex" : "none";

    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(panel);

    // Any real interaction during the 3s auto-expanded window cancels the
    // pending collapse. Collapsing by hand also mutes auto-expand for this
    // video (an explicit "not now" from the user).
    ["pointerdown", "wheel", "keydown"].forEach((evt) => {
        panel.addEventListener(evt, (e) => {
            if (!jrpdAutoExpandActive) return;
            if (evt === "pointerdown" && e.target && typeof e.target.closest === "function" &&
                e.target.closest(".jrpd-collapse-btn")) {
                jrpdMuteAutoExpandForVideo();
            }
            jrpdCancelAutoCollapse();
        }, true);
    });

    // Directional resize: drag any edge or corner (w/n move position, e/s grow size).
    try {
        if (typeof jrpdEnableDirectionalResize === "function") {
            jrpdEnableDirectionalResize(panel, {
                minWidth: 280,
                minHeight: 200,
                onResizeEnd: (r) => jrpdSavePanelGeometry({
                    width: r.width,
                    height: resultsPanelCollapsed ? jrpdPanelPersistHeight(panel) : r.height,
                    left: r.left,
                    top: r.top
                })
            });
        }
    } catch (e) {}
    // Restore the last collapse/expand state (control-bar opens force collapse).
    if (prefs.panelCollapsed === true) setResultsPanelCollapsed(true, false);
    updatePanelToggleButton();

    if (isVisibleByDefault) {
        setTimeout(() => fetchResultsFile(), 100);
    }
}

function parseResultsLine(line) {
    const match = line.match(/^(\d+:\d{2}(?::\d{2})?)\s?(.*)/);
    if (!match) return null;
    let song = (match[2] || "").trim();
    let flagged = false;
    // Strip trailing 🚩 manual-review marker (written by /toggle_flag)
    if (/\s*🚩\s*$/.test(song)) {
        flagged = true;
        song = song.replace(/\s*🚩\s*$/, "").trim();
    }
    return { ts: match[1], song: song, flagged: flagged };
}

/**
 * Rebuild the local flag set from parsed result lines (file is source of truth).
 * This picks up markers added/removed by hand in results.txt on reload.
 * @param {Array} parsed - Parsed entries with ts/flagged fields
 */
function syncFlagsFromParsed(parsed) {
    if (typeof flaggedTimestamps === "undefined") return;
    const next = new Set(parsed.filter(e => e.flagged).map(e => e.ts));
    // This runs on every render (i.e. at least once per poll tick). Skip the
    // reassign + synchronous localStorage write when nothing actually changed.
    let same = next.size === flaggedTimestamps.size;
    if (same) {
        for (const t of next) {
            if (!flaggedTimestamps.has(t)) { same = false; break; }
        }
    }
    if (same) return;
    flaggedTimestamps = next;
    saveFlaggedTimestamps();
}

let lastRenderedLinesJson = "";
let lastRenderedSourcesJson = "";
let lastRenderedEndsJson = "";

/**
 * Reset identification detection snapshot (call on video change).
 * Next fetch only snapshots, never highlights or auto-expands for pre-existing rows.
 * @returns {void}
 */
function jrpdResetIdentDetection() {
    try {
        jrpdPrevResultsMap = null;
        jrpdLatestIdentTs = null;
        jrpdLatestIdentOk = false;
        jrpdLatestIdentNeedsScroll = false;
        jrpdCancelAutoCollapse();
        jrpdAutoExpandMutedVid = null;
        jrpdAutoCollapseSuppressed = false; // Finish latch is per-video
    } catch (e) {}
}

/**
 * Style a row as the latest identification (success = green, fail = orange).
 * Uses background + left border + glow so it stays distinct from the
 * yellow selection outline and the red/grey default row colors.
 * @param {HTMLElement} row - Result row element
 * @param {boolean} ok - True for success, false for fail
 * @returns {void}
 */
function jrpdStyleRowAsLatest(row, ok) {
    if (!row) return;
    row.setAttribute("data-jrpd-latest", ok ? "ok" : "fail");
    if (ok) {
        row.style.background = "#1d3b2a";
        row.style.borderLeft = "3px solid #4caf50";
        row.style.boxShadow = "0 0 0 1px #4caf50, 0 0 10px rgba(76,175,80,0.55)";
    } else {
        row.style.background = "#3a2415";
        row.style.borderLeft = "3px solid #ff9800";
        row.style.boxShadow = "0 0 0 1px #ff9800, 0 0 10px rgba(255,152,0,0.55)";
    }
}

/**
 * Restore a row to its default (non-latest) colors based on content.
 * @param {HTMLElement} row - Result row element
 * @returns {void}
 */
function jrpdClearRowLatestStyle(row) {
    if (!row) return;
    row.removeAttribute("data-jrpd-latest");
    row.style.boxShadow = "";
    const isGap = row.querySelector(".gapLabel") !== null;
    const songSpan = row.querySelector(".songContainer span[title]");
    const isProcessing = !!songSpan && (songSpan.title === "Processing..." || /Identifying/.test(songSpan.textContent || ""));
    if (isGap) {
        row.style.background = "#2a1a1a";
        row.style.borderLeft = "3px solid #ff5252";
    } else if (isProcessing) {
        row.style.background = "#232015";
        row.style.borderLeft = "3px solid #ffb74d";
    } else {
        row.style.background = "#1e1e30";
        row.style.borderLeft = "none";
    }
}

/**
 * Record the latest identification and highlight its row.
 * Only one row is highlighted at a time; previous highlight is cleared.
 * @param {string} ts - Timestamp of the identified row
 * @param {boolean} ok - True for success, false for fail
 * @param {boolean} [scroll=true] - Scroll the row into view
 * @returns {void}
 */
function jrpdSetLatestIdent(ts, ok, scroll = true) {
    try {
        if (!ts) return;
        jrpdLatestIdentTs = ts;
        jrpdLatestIdentOk = !!ok;
        try { jrpdLatestIdentNeedsScroll = !scroll; } catch (e) {}
        const list = document.getElementById("jrpd-results-list");
        if (!list) return;
        list.querySelectorAll("[data-jrpd-latest]").forEach(r => {
            if (r.getAttribute("data-row-ts") !== ts) jrpdClearRowLatestStyle(r);
        });
        const row = list.querySelector(`[data-row-ts="${ts}"]`);
        if (row) {
            jrpdStyleRowAsLatest(row, !!ok);
            if (scroll) {
                try { row.scrollIntoView({ behavior: "smooth", block: "nearest" }); } catch (e) {}
            }
        }
    } catch (e) {
        console.warn("JRPD: set latest ident failed", e);
    }
}

/**
 * Detect automatic identifications from a fresh /results_file payload.
 * Fires once per row when it transitions Processing... -> resolved song (success)
 * or Processing... -> empty gap (fail). First poll only snapshots.
 * @param {string[]} lines - Raw results.txt lines
 * @returns {void}
 */
function jrpdDetectIdentifications(lines) {
    try {
        const parsed = (lines || []).map(l => parseResultsLine(l)).filter(Boolean);
        const newMap = {};
        parsed.forEach(e => { newMap[e.ts] = e.song || ""; });
        if (typeof jrpdPrevResultsMap === "undefined" || jrpdPrevResultsMap === null) {
            jrpdPrevResultsMap = newMap;
            return;
        }
        const prevMap = jrpdPrevResultsMap;
        jrpdPrevResultsMap = newMap;
        const justResolved = [];
        Object.keys(newMap).forEach(ts => {
            const prev = prevMap[ts];
            const cur = newMap[ts];
            // Brand-new ts that arrived already resolved (e.g. after reload): skip, not a fresh identification.
            if (prev === "Processing..." && cur !== "Processing...") {
                justResolved.push(ts);
            }
        });
        if (justResolved.length) {
            // Highlight the chronologically latest resolved row when several
            // finish in the same poll.
            let latestTs = justResolved[0];
            try {
                if (typeof parseTimestampToSeconds === "function") {
                    latestTs = justResolved.slice().sort((a, b) => parseTimestampToSeconds(a) - parseTimestampToSeconds(b)).pop();
                }
            } catch (e) {}
            jrpdSetLatestIdent(latestTs, !!newMap[latestTs], false);
            // Auto-pop the panel for any result: matched song or no-match gap.
            jrpdAutoExpandOnIdentResult();
        }
    } catch (e) {
        console.warn("JRPD: ident detection failed", e);
    }
}

/**
 * Update song text and edit-button routing for an existing row.
 * Used by both the incremental in-place path and updateSingleResultRow so the
 * edit button always reflects the resolved row text, not a stale arg.
 * @param {HTMLElement} row
 * @param {string} resolvedSong - The canonical resolved song text for this row.
 * @returns {boolean} False if the row structure needs a full rebuild.
 */
function updateSongInRow(row, resolvedSong) {
    const isGap = !resolvedSong;
    const songContainer = row.querySelector(".songContainer");
    if (!songContainer) return true;
    const songSpan = songContainer.querySelector("span[title]");
    if (!songSpan) return true;
    if (isGap) {
        // Row turned into a gap: structure must be rebuilt.
        return false;
    }
    if (resolvedSong === "Processing...") {
        songSpan.textContent = "⏳ Identifying...";
        songSpan.title = "Processing...";
        songSpan.style.color = "#ffb74d";
        songSpan.style.fontStyle = "italic";
        row.style.background = "#232015";
        row.style.borderLeft = "3px solid #ffb74d";
        row.style.boxShadow = "";
    } else {
        songSpan.textContent = resolvedSong;
        songSpan.title = resolvedSong;
        songSpan.style.color = "#ccc";
        songSpan.style.fontStyle = "normal";
        row.style.background = "#1e1e30";
        row.style.borderLeft = "none";
        row.style.boxShadow = "";
    }
    // Preserve latest-identification highlight (it uses bg/border/glow too).
    try {
        const ts = row.getAttribute("data-row-ts");
        if (typeof jrpdLatestIdentTs !== "undefined" && jrpdLatestIdentTs === ts) {
            jrpdStyleRowAsLatest(row, !!jrpdLatestIdentOk);
        } else {
            row.removeAttribute("data-jrpd-latest");
        }
    } catch (e) {}
    const editBtn = songContainer.querySelector("button");
    if (editBtn) {
        const ts = row.getAttribute("data-row-ts");
        const effectiveSong = songSpan.title || songSpan.textContent.trim();
        const isEffectiveProcessing = effectiveSong === "Processing..." || effectiveSong === "⏳ Identifying...";
        const newEditBtn = editBtn.cloneNode(true);
        newEditBtn.title = isEffectiveProcessing ? "Assign song from database" : "Edit song variables";
        newEditBtn.onclick = (e) => {
            e.stopPropagation();
            if (isEffectiveProcessing) {
                reviewSelectedTs = ts;
                showSongPanels(ts);
            } else {
                showEditSongFormForRow(ts, effectiveSong);
            }
        };
        editBtn.parentNode.replaceChild(newEditBtn, editBtn);

        // A row that just resolved in-place needs the RAW text button added
        if (!isEffectiveProcessing && !songContainer.querySelector("button[data-raw-edit]")) {
            songContainer.appendChild(createRawEditButton(ts, effectiveSong));
        }
    }
    return true;
}

function fetchResultsFile(options = {}) {
    const { forceFullRender = false, preserveScroll = true } = options;
    reviewFetch(getReviewServerUrl() + "/results_file")
    .then(r => {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
    })
    .then(data => {
        const lines = data.lines || [];
        const linesJson = JSON.stringify(lines);
        // Engine provenance changes can happen without the song text changing
        // (e.g. applying an engine's identical answer), so include it in the
        // no-change check and keep the hover map fresh.
        const sources = data.sources || {};
        const sourcesJson = JSON.stringify(sources);
        // Gap ends (END marks) live outside results.txt lines, so an ends-only
        // change must also defeat the no-change check and force a rebuild
        // (the incremental path only diffs parsed lines).
        const ends = data.ends || {};
        const endsJson = JSON.stringify(ends);
        const endsChanged = endsJson !== lastRenderedEndsJson;
        if (!forceFullRender && data.mtime && data.mtime === reviewLastMtime
            && linesJson === lastRenderedLinesJson && sourcesJson === lastRenderedSourcesJson
            && !endsChanged) {
            return;
        }
        reviewLastMtime = data.mtime || 0;
        lastRenderedLinesJson = linesJson;
        lastRenderedSourcesJson = sourcesJson;
        lastRenderedEndsJson = endsJson;
        if (typeof jrpdRowSources !== "undefined") jrpdRowSources = sources;
        if (typeof jrpdRowEnds !== "undefined") jrpdRowEnds = ends;
        console.log("JRPD: results updated:", lines.length, "lines");
        if (typeof updateStartBtn === "function") updateStartBtn(true);
        jrpdDetectIdentifications(lines);
        renderResultsPanel(lines, { forceFullRender: forceFullRender || endsChanged, preserveScroll });
    })
    .catch(e => {
        // Server may be starting up or not yet running
        if (typeof updateStartBtn === "function") updateStartBtn(false);
        const list = document.getElementById("jrpd-results-list");
        if (list && list.querySelectorAll("[data-result-row]").length === 0) {
            if (!list.querySelector(".jrpd-offline-msg")) {
                list.textContent = "";
                const msg = document.createElement("div");
                msg.className = "jrpd-offline-msg";
                msg.style.cssText = "color: #ffb74d; font-style: italic; text-align: center; padding: 24px 10px; font-size: 11px; line-height: 1.5;";
                msg.textContent = "⏳ Server offline — click ▶ Start in the panel header to launch the pipeline (or run python label_marks_complete.py manually).";
                list.appendChild(msg);
            }
        }
    });
}

/**
 * Update a single result row without full re-render.
 * @param {string} timestamp - The timestamp of the row to update
 * @param {string} newSong - The new song text
 * @returns {boolean} True if update was successful
 */
function updateSingleResultRow(timestamp, newSong) {
    const list = document.getElementById("jrpd-results-list");
    if (!list) return false;
    
    const row = list.querySelector(`[data-row-ts="${timestamp}"]`);
    if (!row) return false;
    
    const wasGap = row.querySelector(".gapLabel") !== null;
    const isNowGap = !newSong;
    
    if (wasGap !== isNowGap) {
        return false; // gap status changed: rebuild the row structure
    }
    if (isNowGap) {
        return true;
    }
    return updateSongInRow(row, newSong);
}

/**
 * Add a mark optimistically to the live results panel.
 * @param {string} ts - Formatted timestamp (e.g. "1:30")
 * @param {string} [status="Processing..."] - Song text / status
 */
function addOptimisticResultRow(ts, status = "Processing...") {
    const list = document.getElementById("jrpd-results-list");
    if (!list) return;

    // Remove empty message if present
    const emptyMsg = list.querySelector(".jrpd-empty-msg");
    if (emptyMsg) emptyMsg.remove();

    // Check if timestamp already exists
    const existing = list.querySelector(`[data-row-ts="${ts}"]`);
    if (existing) return;

    // Insert just before the next chronologically larger row (O(log n) scan
    // for the position, then a single insertBefore). The old path cleared the
    // whole list and rebuilt every row, which barfed with large results lists.
    const allRows = Array.from(list.querySelectorAll("[data-result-row]"));
    const tNew = typeof parseTimestampToSeconds === "function" ? parseTimestampToSeconds(ts) : 0;
    let insertIdx = allRows.length;
    for (let i = 0; i < allRows.length; i++) {
        const t = parseTimestampToSeconds(allRows[i].getAttribute("data-row-ts"));
        if (t > tNew) { insertIdx = i; break; }
    }

    const row = createResultRow({ ts: ts, song: status, flagged: false });
    if (insertIdx < allRows.length) {
        allRows[insertIdx].parentNode.insertBefore(row, allRows[insertIdx]);
    } else {
        list.appendChild(row);
    }
    // The brand-new row is never flagged, so only stale-adjacent rows could
    // diverge; cheap single-row sync instead of rebuilding everything.
    const adj = allRows[insertIdx];
    if (adj && !adj.querySelector(".flagBadge") &&
        typeof flaggedTimestamps !== "undefined" && flaggedTimestamps.has(adj.getAttribute("data-row-ts"))) {
        syncRowFlagInPlace(adj);
    }

    // Auto-scroll to newly added row
    row.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

/**
 * Update a row's flag UI in place when it diverges from flaggedTimestamps.
 * Avoids the previous "walk every row's flag badge after every insert" pass.
 * @param {HTMLElement} row - Row element to sync
 * @returns {void}
 */
function syncRowFlagInPlace(row) {
    if (!row) return;
    const ts = row.getAttribute("data-row-ts");
    const isFlagged = typeof flaggedTimestamps !== "undefined" && flaggedTimestamps.has(ts);
    const hasBadge = row.querySelector(".flagBadge") !== null;
    if (hasBadge === isFlagged) {
        // Also keep the flag button label in step when created before a flag landed.
        const flagBtn = row.querySelector(".flagBtn");
        if (flagBtn) {
            const want = isFlagged ? "🚩" : "🏳️";
            if (flagBtn.textContent !== want) {
                flagBtn.textContent = want;
                flagBtn.title = isFlagged ? "Unflag (done)" : "Flag for manual fix";
                flagBtn.style.background = isFlagged ? "#ffeb3b" : "transparent";
                flagBtn.style.opacity = isFlagged ? "1" : "0.45";
            }
        }
        return;
    }
    if (isFlagged) {
        const badge = document.createElement("span");
        badge.className = "flagBadge";
        badge.textContent = "🚩 CHECK";
        badge.style.cssText = "background: #ffeb3b; color: #000; font-weight: bold; padding: 1px 6px; border-radius: 3px; font-size: 10px; flex-shrink: 0; margin-left: auto; white-space: nowrap;";
        row.appendChild(badge);
    } else {
        const badge = row.querySelector(".flagBadge");
        if (badge) badge.remove();
    }
}

/**
 * Remove a mark optimistically from the live results panel (for UNDO).
 * @param {string} ts - Formatted timestamp
 */
function removeOptimisticResultRow(ts) {
    const list = document.getElementById("jrpd-results-list");
    if (!list) return;
    const row = list.querySelector(`[data-row-ts="${ts}"]`);
    if (row) {
        row.remove();
    }
    try {
        if (typeof jrpdLatestIdentTs !== "undefined" && jrpdLatestIdentTs === ts) {
            jrpdLatestIdentTs = null;
            jrpdLatestIdentOk = false;
            jrpdLatestIdentNeedsScroll = false;
        }
    } catch (e) {}
    const remaining = list.querySelectorAll("[data-result-row]");
    if (remaining.length === 0) {
        renderResultsPanel([]);
    }
}
// Make accessible globally
if (typeof window !== "undefined") {
    window.addOptimisticResultRow = addOptimisticResultRow;
    window.removeOptimisticResultRow = removeOptimisticResultRow;
}

/**
 * Native tooltip text naming the engine that supplied a row's song.
 * Looked up from the session-only provenance map at call time, so in-place
 * row updates never need to patch titles. The song span's own title (the
 * canonical song text) is deliberately left alone.
 */
function jrpdEngineLabel(key) {
    const def = JRPD_ENGINE_DEFS.find(d => d.key === key);
    return (def && def.label) || key || "engine";
}

function jrpdRowSourceTitle(ts, isProcessing, isGap) {
    if (isProcessing) return `Identifying… (${jrpdGetEngineOrder().map(k => jrpdEngineLabel(k)).join(" → ")})`;
    if (!ts) return "";
    const engine = (typeof jrpdRowSources !== "undefined" && jrpdRowSources[ts]) || "";
    if (engine) return "Source: " + jrpdEngineLabel(engine);
    if (isGap) return "No engine match";
    return "Source: unknown (manual edit)";
}

/**
 * Create a result row element.
 * @param {Object} entry - The entry object with ts, song and flagged properties
 * @returns {HTMLElement} The row element
 */
function createResultRow(entry) {
    const isGap = !entry.song;
    const isProcessing = entry.song === "Processing...";
    const row = document.createElement("div");
    row.setAttribute("data-result-row", "1");
    row.setAttribute("data-row-ts", entry.ts);
    const sourceTitle = jrpdRowSourceTitle(entry.ts, isProcessing, isGap);
    if (sourceTitle) row.title = sourceTitle;
    let rowBg = "background: #1e1e30;";
    if (isGap) {
        rowBg = "background: #2a1a1a; border-left: 3px solid #ff5252;";
    } else if (isProcessing) {
        rowBg = "background: #232015; border-left: 3px solid #ffb74d;";
    }
    row.style.cssText = `padding: 4px 8px; margin-bottom: 2px; border-radius: 5px; font-size: ${reviewFontSize}px; display: flex; align-items: center; gap: 6px; transition: outline 0.15s; min-height: 24px; ${rowBg}`;

    if (reviewSelectedTs === entry.ts) {
        row.style.outline = "2px solid #ffeb3b";
        row.style.outlineOffset = "-1px";
    }

    // Row clicks are inert; the panel opens only via the ➕ button or the
    // ✏️ button on "Processing..." rows.

    // Play button (seek only — does NOT open the song panel, does NOT loop)
    const seekBtn = document.createElement("button");
    seekBtn.textContent = "▶";
    seekBtn.title = `Seek to ${entry.ts}`;
    const btnColor = isGap ? "#c62828" : (isProcessing ? "#6d4c00" : "#0f3460");
    seekBtn.style.cssText = `padding: 1px 6px; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; flex-shrink: 0; background: ${btnColor}; color: #ccc;`;
    seekBtn.onclick = (e) => {
        e.stopPropagation();
        const startSec = parseTimestampToSeconds(entry.ts);
        const video = document.querySelector('video.html5-main-video') || document.querySelector('video');
        if (!video) return;
        video.currentTime = startSec;
        video.play();
    };
    row.appendChild(seekBtn);

    // Add-song button (opens the song panel for this row)
    const addSongBtn = document.createElement("button");
    addSongBtn.textContent = "➕";
    addSongBtn.title = `Add/select song for ${entry.ts}`;
    addSongBtn.className = "addSongBtn";
    addSongBtn.style.cssText = "padding: 1px 5px; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; flex-shrink: 0; background: #2e7d32; color: white;";
    addSongBtn.onclick = (e) => {
        e.stopPropagation();
        const list = document.getElementById("jrpd-results-list");
        if (list) list.querySelectorAll("[data-result-row]").forEach(r => { r.style.outline = "none"; });
        row.style.outline = "2px solid #ffeb3b";
        row.style.outlineOffset = "-1px";
        showSongPanels(entry.ts);
    };
    row.appendChild(addSongBtn);

    // Flag button (mark row for manual fix in results.txt)
    const isFlagged = !!entry.flagged || (typeof flaggedTimestamps !== "undefined" && flaggedTimestamps.has(entry.ts));
    const flagBtn = document.createElement("button");
    flagBtn.textContent = isFlagged ? "🚩" : "🏳️";
    flagBtn.title = isFlagged ? "Unflag (done)" : "Flag for manual fix";
    flagBtn.className = "flagBtn";
    flagBtn.style.cssText = `padding: 1px 4px; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; flex-shrink: 0; background: ${isFlagged ? "#ffeb3b" : "transparent"}; opacity: ${isFlagged ? "1" : "0.45"};`;
    flagBtn.onclick = (e) => {
        e.stopPropagation();
        toggleFlagMark(entry.ts);
    };
    row.appendChild(flagBtn);

    // Clear button (leave row blank / delete current content)
    const clearBtn = document.createElement("button");
    clearBtn.textContent = "🧹";
    clearBtn.title = `Clear song (leave ${entry.ts} blank)`;
    clearBtn.className = "clearBtn";
    clearBtn.style.cssText = "padding: 1px 4px; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; flex-shrink: 0; background: transparent; opacity: 0.7;";
    clearBtn.onclick = (e) => {
        e.stopPropagation();
        clearResultRow(entry.ts);
    };
    row.appendChild(clearBtn);

    // Delete-row button (remove the entire row, timestamp included)
    const deleteBtn = document.createElement("button");
    deleteBtn.textContent = "🗑️";
    deleteBtn.title = `Delete entire row ${entry.ts} including timestamp`;
    deleteBtn.className = "deleteBtn";
    deleteBtn.style.cssText = "padding: 1px 4px; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; flex-shrink: 0; background: transparent; opacity: 0.7;";
    deleteBtn.onclick = (e) => {
        e.stopPropagation();
        deleteResultRow(entry.ts);
    };
    row.appendChild(deleteBtn);

    // Re-identify button (all 4 engines: Shazam + NetEase + AHA + ACRCloud, pick result).
    // The job runs in the background, one at a time: while this row's job
    // runs, clicking the ⏳ button cancels it; other rows' buttons are
    // disabled until it ends.
    const acrBtn = document.createElement("button");
    acrBtn.className = "acrBtn";
    acrBtn.setAttribute("data-acr-ts", entry.ts);
    acrBtn.style.cssText = "padding: 1px 4px; border: none; border-radius: 3px; cursor: pointer; font-size: 11px; flex-shrink: 0; background: transparent; opacity: 0.7;";
    applyAcrBtnState(acrBtn, entry.ts);
    acrBtn.onclick = (e) => {
        e.stopPropagation();
        if (acrBtn.dataset.busy === "1") {
            cancelIdentifyJob(entry.ts);
        } else {
            identifyRowWithAll(entry.ts, acrBtn);
        }
    };
    row.appendChild(acrBtn);

    const tsSpan = document.createElement("span");
    tsSpan.className = "tsSpan";
    tsSpan.textContent = entry.ts;
    // The timestamp has no title of its own, so hovering it also shows the
    // engine even though the song span keeps its canonical-text tooltip.
    if (sourceTitle) tsSpan.title = sourceTitle;
    const tsColor = isGap ? "#ff8a80" : (isProcessing ? "#ffb74d" : "#82b1ff");
    tsSpan.style.cssText = `font-family: monospace; flex-shrink: 0; min-width: 42px; font-size: inherit; color: ${tsColor}; ${isGap ? "font-weight: bold;" : ""}`;
    row.appendChild(tsSpan);

    // Recorded gap end (END during live marking), when this segment has one.
    const rowEndTs = (typeof jrpdRowEnds !== "undefined" && jrpdRowEnds) ? jrpdRowEnds[entry.ts] : null;
    if (rowEndTs) {
        const endSpan = document.createElement("span");
        endSpan.className = "gapEndLabel";
        endSpan.textContent = `→ ${rowEndTs}`;
        endSpan.title = `Gap ends ${rowEndTs}`;
        endSpan.style.cssText = "color: #ef6c00; font-size: inherit; flex-shrink: 0;";
        row.appendChild(endSpan);
    }

    if (isGap) {
        const gapLabel = document.createElement("span");
        gapLabel.className = "gapLabel";
        gapLabel.textContent = "(empty)";
        gapLabel.style.cssText = "color: #666; font-style: italic; font-size: inherit;";
        row.appendChild(gapLabel);
    } else {
        // Create container for song info and edit button
        const songContainer = document.createElement("div");
        songContainer.className = "songContainer";
        songContainer.style.cssText = "display: flex; align-items: flex-start; gap: 5px; flex-grow: 1;";

        const songSpan = document.createElement("span");
        if (isProcessing) {
            songSpan.textContent = "⏳ Identifying...";
            songSpan.style.cssText = "color: #ffb74d; font-style: italic; word-break: break-word; white-space: normal; font-size: inherit; flex-grow: 1;";
            songSpan.title = "Processing...";
        } else {
            songSpan.textContent = entry.song;
            songSpan.style.cssText = "color: #ccc; word-break: break-word; white-space: normal; font-size: inherit; flex-grow: 1;";
            songSpan.title = entry.song;
        }
        songContainer.appendChild(songSpan);

        // Add edit button for existing songs or processing items
        const editBtn = document.createElement("button");
        editBtn.textContent = "✏️";
        editBtn.title = isProcessing ? "Assign song from database" : "Edit song variables";
        editBtn.style.cssText = "padding: 2px 4px; background: #444; color: #ccc; border: none; border-radius: 3px; cursor: pointer; font-size: 10px; flex-shrink: 0;";
        editBtn.onclick = (e) => {
            e.stopPropagation();
            if (isProcessing) {
                reviewSelectedTs = entry.ts;
                showSongPanels(entry.ts);
            } else {
                showEditSongFormForRow(entry.ts, entry.song);
            }
        };
        songContainer.appendChild(editBtn);

        // RAW edit button: edit the literal text stored on this results.txt line
        if (!isProcessing) {
            songContainer.appendChild(createRawEditButton(entry.ts, entry.song));
        }

        row.appendChild(songContainer);
    }

    // Flag badge at the end of the row (mirrors the 🚩 marker in results.txt)
    if (!!entry.flagged || (typeof flaggedTimestamps !== "undefined" && flaggedTimestamps.has(entry.ts))) {
        const badge = document.createElement("span");
        badge.className = "flagBadge";
        badge.textContent = "🚩 CHECK";
        badge.style.cssText = "background: #ffeb3b; color: #000; font-weight: bold; padding: 1px 6px; border-radius: 3px; font-size: 10px; flex-shrink: 0; margin-left: auto; white-space: nowrap;";
        row.appendChild(badge);
    }

    // Latest-identification highlight (survives full rebuilds)
    try {
        if (typeof jrpdLatestIdentTs !== "undefined" && jrpdLatestIdentTs === entry.ts) {
            jrpdStyleRowAsLatest(row, !!jrpdLatestIdentOk);
        }
    } catch (e) {}
    
    return row;
}

// Deferred full-rebuild state (see renderResultsPanel). A full rebuild sets
// list.textContent = "", detaching the button under the cursor; if that lands
// between mousedown and mouseup, the click is silently lost.
let jrpdPendingFullRerender = null;
let jrpdPendingRerenderTimer = null;
// True only while a press is physically in flight (mousedown..mouseup).
// A button that merely holds focus (e.g. the last clicked 🧹) is NOT an
// interaction — treating focus as "pointer present" used to keep the rebuild
// deferred forever, leaving server-side edits invisible in the panel.
let jrpdListPointerDown = false;
const JRPD_RERENDER_DEFER_MS = 700;
const JRPD_RERENDER_MAX_DEFER_MS = 2500;

function jrpdResultsListHasPointer() {
    try {
        const list = document.getElementById("jrpd-results-list");
        if (!list) return false;
        if (list.matches(":hover")) return true;
        // Press in flight: covers the "drag off the list mid-click" window,
        // where the click target still exists and must not be detached.
        if (jrpdListPointerDown) return true;
    } catch (e) {}
    return false;
}

function jrpdFlushPendingRerender(fromLeave) {
    if (jrpdPendingRerenderTimer) { clearTimeout(jrpdPendingRerenderTimer); jrpdPendingRerenderTimer = null; }
    const pending = jrpdPendingFullRerender;
    if (!pending) return;
    // Over the list and inside the deferral budget: re-arm instead of
    // rebuilding under a possibly in-flight click.
    if (jrpdResultsListHasPointer() && Date.now() - pending.firstDeferAt < JRPD_RERENDER_MAX_DEFER_MS) {
        jrpdPendingRerenderTimer = setTimeout(() => jrpdFlushPendingRerender(false), JRPD_RERENDER_DEFER_MS);
        return;
    }
    // Either the pointer left the list (safe to rebuild now) or the budget
    // expired (rebuild anyway). The pending object carries its own start time,
    // so this cap can never be reset by a later re-deferral: at worst the
    // panel rebuilds ~3s after the change even if the mouse never leaves.
    jrpdPendingFullRerender = null;
    renderResultsPanel(pending.lines, { forceFullRender: pending.forceFullRender, preserveScroll: pending.preserveScroll, noDefer: true });
}

function renderResultsPanel(lines, options = {}) {
    const { forceFullRender = false, preserveScroll = true } = options;
    const list = document.getElementById("jrpd-results-list");
    if (!list) {
        console.log("JRPD: [DEBUG] renderResultsPanel - list element not found");
        return;
    }

    // A deferred full rebuild is pending and the pointer has left the list:
    // fold it into this render (this call carries the latest lines).
    if (!jrpdResultsListHasPointer() && jrpdPendingFullRerender) {
        jrpdPendingFullRerender = null;
        if (jrpdPendingRerenderTimer) { clearTimeout(jrpdPendingRerenderTimer); jrpdPendingRerenderTimer = null; }
    }
    
    console.log("JRPD: [DEBUG] renderResultsPanel called with", lines.length, "lines");
    
    const parsed = lines.map(l => parseResultsLine(l)).filter(Boolean);

    // File is the source of truth for flags (also picks up hand edits in results.txt)
    syncFlagsFromParsed(parsed);
    
    // Save scroll position before any modifications
    const savedScrollTop = list.scrollTop;
    const wasAtBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    
    // Empty state
    if (parsed.length === 0) {
        list.textContent = "";
        const emptyMsg = document.createElement("div");
        emptyMsg.className = "jrpd-empty-msg";
        emptyMsg.textContent = "No marks yet. Press 'A' to mark songs.";
        emptyMsg.style.cssText = "color: #777; font-style: italic; text-align: center; padding: 24px 10px; font-size: 12px;";
        list.appendChild(emptyMsg);
        return;
    }
    
    // Try incremental update if not forced
    if (!forceFullRender) {
        const existingRows = list.querySelectorAll("[data-result-row]");
        
        // Check if we can do incremental update (same number of rows)
        if (existingRows.length === parsed.length) {
            let needsFullRebuild = false;
            
            // First pass: check if timestamps match
            existingRows.forEach((row, idx) => {
                if (row.getAttribute("data-row-ts") !== parsed[idx].ts) {
                    needsFullRebuild = true;
                }
            });
            
            if (!needsFullRebuild) {
                // Second pass: try to update each row in place
                existingRows.forEach((row, idx) => {
                    const entry = parsed[idx];
                    const wasGap = row.querySelector(".gapLabel") !== null;
                    const isNowGap = !entry.song;
                    
                    // If gap status changed, rebuild just this row. A whole-list
                    // rebuild for a single row transition costs O(n) DOM churn on
                    // every resolution; swapping one row is room-temperature.
                    // Only defer when a press is actually in flight — detaching
                    // the row between mousedown and mouseup would eat the click.
                    // Merely hovering (even right after our own button click)
                    // is safe: that interaction already ended.
                    if (wasGap !== isNowGap) {
                        if (!jrpdListPointerDown) {
                            try {
                                row.replaceWith(createResultRow(entry));
                                return;
                            } catch (e) { /* fall through to full rebuild */ }
                        }
                        needsFullRebuild = true;
                        return;
                    }
                    
                    // Update song text if not a gap
                    if (!isNowGap) {
                        const songSpan = row.querySelector(".songContainer span[title]");
                        if (songSpan && songSpan.title !== entry.song) {
                            if (!updateSongInRow(row, entry.song)) {
                                needsFullRebuild = true;
                            }
                        }
                    }

                    // Sync flag badge/button with the file marker (covers hand edits)
                    const hasBadge = row.querySelector(".flagBadge") !== null;
                    if (hasBadge !== !!entry.flagged) {
                        updateFlagRowState(entry.ts);
                    }

                    // Provenance can change with identical song text (applying
                    // an engine's answer), so refresh the native tooltip too.
                    try {
                        const span = row.querySelector(".songContainer span[title]");
                        const isProcessingRow = !!span && span.title === "Processing...";
                        const srcTitle = jrpdRowSourceTitle(entry.ts, isProcessingRow, isNowGap);
                        if (srcTitle) {
                            row.title = srcTitle;
                            const tsSpan = row.querySelector(".tsSpan");
                            if (tsSpan) tsSpan.title = srcTitle;
                        }
                    } catch (e) {}
                });
                if (!needsFullRebuild) {
                    // A fresh identification just landed: bring its row into view once.
                    try {
                        if (typeof jrpdLatestIdentNeedsScroll !== "undefined" && jrpdLatestIdentNeedsScroll && jrpdLatestIdentTs) {
                            jrpdLatestIdentNeedsScroll = false;
                            const latestRow = list.querySelector(`[data-row-ts="${jrpdLatestIdentTs}"]`);
                            if (latestRow) {
                                jrpdStyleRowAsLatest(latestRow, !!jrpdLatestIdentOk);
                                latestRow.scrollIntoView({ behavior: "smooth", block: "nearest" });
                                return;
                            }
                        }
                    } catch (e) {}
                    // Restore scroll position and return
                    if (preserveScroll) {
                        list.scrollTop = savedScrollTop;
                    }
                    return; // Done, no full rebuild needed
                }
            }
        }
    }
    
    // Full rebuild needed. This destroys every row button, so if it lands
    // between mousedown and mouseup on a button, no click event ever fires
    // and the user has to click a second time. Defer while the pointer is
    // over the list (or a press is in flight); in-place song-text updates
    // above have already been applied, so nothing goes visibly stale.
    // The pending object carries its own start time: the deferral cap is
    // NEVER reset, so a parked pointer still gets a rebuild after at most
    // ~JRPD_RERENDER_MAX_DEFER_MS + JRPD_RERENDER_DEFER_MS.
    if (jrpdResultsListHasPointer() && !options.noDefer) {
        const now = Date.now();
        if (!jrpdPendingFullRerender) {
            jrpdPendingFullRerender = { lines, forceFullRender, preserveScroll, firstDeferAt: now };
        } else {
            // A newer set of lines arrived while the rebuild is pending:
            // refresh the carried data, keep the original cap start time.
            jrpdPendingFullRerender.lines = lines;
            jrpdPendingFullRerender.forceFullRender = forceFullRender;
            jrpdPendingFullRerender.preserveScroll = preserveScroll;
        }
        if (now - jrpdPendingFullRerender.firstDeferAt < JRPD_RERENDER_MAX_DEFER_MS) {
            if (!jrpdPendingRerenderTimer) {
                jrpdPendingRerenderTimer = setTimeout(() => jrpdFlushPendingRerender(false), JRPD_RERENDER_DEFER_MS);
            }
            return;
        }
        // Cap expired while the pointer is still parked: fall through and
        // rebuild now (the flush timer cannot defer again, so this is how
        // every deferral loop terminates).
    }
    jrpdPendingFullRerender = null;
    list.textContent = "";

    parsed.forEach((entry) => {
        list.appendChild(createResultRow(entry));
    });

    // A fresh identification just landed: bring its row into view once
    // (overrides the preserved scroll for this render only).
    try {
        if (typeof jrpdLatestIdentNeedsScroll !== "undefined" && jrpdLatestIdentNeedsScroll && jrpdLatestIdentTs) {
            jrpdLatestIdentNeedsScroll = false;
            const latestRow = list.querySelector(`[data-row-ts="${jrpdLatestIdentTs}"]`);
            if (latestRow) {
                latestRow.scrollIntoView({ behavior: "smooth", block: "nearest" });
                return;
            }
        }
    } catch (e) {}

    // Restore scroll position after rebuild (pin to bottom if we were already there)
    if (preserveScroll) {
        list.scrollTop = wasAtBottom ? list.scrollHeight : savedScrollTop;
    }
}

async function showEditSongFormForRow(timestamp, songDisplay) {
    // Resolve the row's display back to its true registration key.
    // Keys are raw engine titles now, so the display cannot be reliably parsed
    // here — ask the server to reverse-match. If there is no linked entry, do
    // NOT fall back to a display-derived key: the edit modal would open with a
    // nonexistent key (empty fields) and any rename would fail with
    // "key not found in songs.json".
    let songKey = null;
    try {
        const resp = await reviewFetch(`${getReviewServerUrl()}/song_key_from_display?ts=${encodeURIComponent(timestamp)}&display=${encodeURIComponent(songDisplay.trim())}`);
        if (resp.ok) {
            const data = await resp.json();
            if (data && data.key) songKey = data.key;
        }
    } catch (e) {
        console.warn("JRPD: song_key_from_display failed", e);
    }
    if (!songKey) {
        showToast("This row isn't linked to a songs.json entry — use the song list panel to edit it.", "#c62828");
        return;
    }

    // Freeze playback for the whole editing session — including the data
    // fetch and the nested MusicBrainz lookup dialog.
    jrpdPauseVideoForEdit();

    // Create overlay modal for editing (show loading state)
    let cancelled = false;
    const overlay = document.createElement("div");
    overlay.className = "jrpd-modal-overlay";
    overlay.style.cssText = "position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); z-index: 10000; display: flex; align-items: center; justify-content: center;";

    const modal = document.createElement("div");
    modal.style.cssText = "background: #2a2a3e; color: #eee; padding: 20px; border-radius: 10px; min-width: 400px; max-width: 600px; max-height: 80vh; overflow-y: auto; box-shadow: 0 4px 24px rgba(0,0,0,0.8);";

    const title = document.createElement("h3");
    title.textContent = `Edit Song: ${songKey}`;
    title.style.marginTop = "0";
    title.style.color = "#82b1ff";
    modal.appendChild(title);

    // Loading message while fetching data
    const loadingMsg = document.createElement("p");
    loadingMsg.textContent = "Loading song data...";
    loadingMsg.style.color = "#aaa";
    modal.appendChild(loadingMsg);

    // Buttons container (only cancel button initially)
    const buttonsDiv = document.createElement("div");
    buttonsDiv.style.cssText = "display: flex; gap: 10px; justify-content: flex-end; margin-top: 20px;";
    
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "Cancel";
    cancelBtn.style.cssText = "padding: 8px 16px; background: #757575; color: white; border: none; border-radius: 4px; cursor: pointer;";
    cancelBtn.onclick = () => {
        cancelled = true;
        jrpdResumeVideoAfterEdit();
        overlay.remove();
    };
    buttonsDiv.appendChild(cancelBtn);
    modal.appendChild(buttonsDiv);

    overlay.appendChild(modal);
    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay);

    // Fetch existing song data from server
    let songData = {};
    try {
        const response = await reviewFetch(`${getReviewServerUrl()}/get_song_data?key=${encodeURIComponent(songKey)}`);
        if (response.ok) {
            songData = await response.json();
        } else {
            console.warn(`Failed to fetch song data: ${response.status}`);
        }
    } catch (e) {
        console.error("Error fetching song data:", e);
    }

    // Remove loading message
    overlay.remove();
    // Cancel during the data fetch must not resurrect the modal.
    if (cancelled) return;

    // Now build the actual form with fetched data
    const overlay2 = document.createElement("div");
    overlay2.className = "jrpd-modal-overlay";
    overlay2.style.cssText = overlay.style.cssText;
    const modal2 = document.createElement("div");
    modal2.style.cssText = modal.style.cssText;
    const title2 = document.createElement("h3");
    title2.textContent = `Edit Song: ${songKey}`;
    title2.style.marginTop = "0";
    title2.style.color = "#82b1ff";
    modal2.appendChild(title2);

    // Create form elements (all possible song fields; empty ones auto-collapsed)
    const form = document.createElement("form");
    form.style.cssText = "display: flex; flex-direction: column; gap: 10px;";

    // Song Key (editable — renaming moves fields to the new key and turns the
    // old key into a remap rule pointing at it)
    const keyLabel = document.createElement("label");
    keyLabel.textContent = "Song Key:";
    keyLabel.style.fontWeight = "bold";
    form.appendChild(keyLabel);

    const keyInput = document.createElement("input");
    keyInput.type = "text";
    keyInput.value = songKey;
    keyInput.title = "Renaming this key: fields move to the new key and the old key becomes a remap rule for future identifications";
    keyInput.style.cssText = "padding: 6px; background: #333; color: white; border: 1px solid #444; border-radius: 4px; margin-bottom: 10px;";
    form.appendChild(keyInput);

    const textDefs = [
        {key: "intl", label: "International Name:", placeholder: "Enter international name", title: ""},
        {key: "artist_orig", label: "Original Artist:", placeholder: "Enter original artist", title: ""},
        {key: "artist_intl", label: "International Artist:", placeholder: "Enter international artist", title: ""},
        {key: "info", label: "Info:", placeholder: "Enter extra info (version, etc.)", title: ""},
        {key: "remap", label: "Remap to (optional):", placeholder: "Enter target song name for remapping", title: "If set, this song name will be automatically remapped to the specified target on next identification"},
    ];
    const boolDefs = [
        {key: "discard", label: "Discard (skip in identification)", title: "If checked, this song is ignored during identification"},
        {key: "see_artist", label: "Require artist match (see_artist)", title: "If checked, title only matches when artist also matches"},
        {key: "intl_override", label: "Force stored intl (intl_override)", title: "If checked, use stored intl without Shazam EN fallback"},
    ];
    const fieldInputs = {};
    const emptyWrappers = [];
    const inputStyle = "padding: 6px; background: #333; color: white; border: 1px solid #444; border-radius: 4px; width: 100%; box-sizing: border-box;";

    textDefs.forEach(def => {
        const wrap = document.createElement("div");
        wrap.style.cssText = "display: flex; flex-direction: column; gap: 4px; margin-bottom: 10px;";
        const lab = document.createElement("label");
        lab.textContent = def.label;
        wrap.appendChild(lab);
        const inp = document.createElement("input");
        inp.type = "text";
        inp.value = songData[def.key] || "";
        inp.placeholder = def.placeholder;
        if (def.title) inp.title = def.title;
        inp.style.cssText = inputStyle;
        wrap.appendChild(inp);
        fieldInputs[def.key] = inp;
        if ((songData[def.key] || "").toString().trim()) form.appendChild(wrap);
        else emptyWrappers.push(wrap);
    });

    boolDefs.forEach(def => {
        const wrap = document.createElement("div");
        wrap.style.cssText = "display: flex; align-items: center; gap: 8px; margin-bottom: 10px;";
        const inp = document.createElement("input");
        inp.type = "checkbox";
        inp.checked = !!songData[def.key];
        inp.style.cssText = "width: 16px; height: 16px; cursor: pointer;";
        if (def.title) inp.title = def.title;
        const lab = document.createElement("label");
        lab.textContent = def.label;
        if (def.title) lab.title = def.title;
        lab.style.cssText = "cursor: pointer; user-select: none;";
        lab.onclick = () => { inp.checked = !inp.checked; };
        wrap.appendChild(inp);
        wrap.appendChild(lab);
        fieldInputs[def.key] = inp;
        if (songData[def.key]) form.appendChild(wrap);
        else emptyWrappers.push(wrap);
    });

    if (emptyWrappers.length) {
        const details = document.createElement("details");
        details.style.cssText = "margin-bottom: 10px; border: 1px solid #444; border-radius: 4px; padding: 6px 8px;";
        const summary = document.createElement("summary");
        summary.textContent = `Show ${emptyWrappers.length} empty fields`;
        summary.style.cssText = "cursor: pointer; color: #aaa; font-size: 12px; user-select: none;";
        details.appendChild(summary);
        emptyWrappers.forEach(w => { w.style.marginBottom = "8px"; w.style.marginTop = "8px"; details.appendChild(w); });
        form.appendChild(details);
    }

    // MusicBrainz metadata lookup: fills the inputs above for review; the
    // Save Changes button below still performs the actual songs.json write.
    const mbzBtn = document.createElement("button");
    mbzBtn.type = "button";
    mbzBtn.textContent = "🔍 MusicBrainz Lookup";
    mbzBtn.title = "Search MusicBrainz and map returned values onto this song's fields";
    mbzBtn.style.cssText = "padding: 6px 10px; background: #1565c0; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 11px; align-self: flex-start; margin-bottom: 4px;";
    mbzBtn.onclick = () => openMusicBrainzLookup(songKey, songData, fieldInputs);

    // songs.json lookup: search existing entries and map any of their
    // values (including the key itself) onto the inputs above.
    const songsBtn = document.createElement("button");
    songsBtn.type = "button";
    songsBtn.textContent = "🔍 Search songs.json";
    songsBtn.title = "Search songs.json and map a found entry's fields (or its key itself) onto this song's fields";
    songsBtn.style.cssText = "padding: 6px 10px; background: #6a1b9a; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 11px; margin-bottom: 4px;";
    songsBtn.onclick = () => openSongsJsonLookup(songKey, songData, fieldInputs, keyInput);

    const lookupRow = document.createElement("div");
    lookupRow.style.cssText = "display: flex; gap: 6px; flex-wrap: wrap; align-self: flex-start;";
    lookupRow.append(mbzBtn, songsBtn);
    form.appendChild(lookupRow);

    // Buttons container
    const buttonsDiv2 = document.createElement("div");
    buttonsDiv2.style.cssText = "display: flex; gap: 10px; justify-content: flex-end;";
    
    const saveBtn = document.createElement("button");
    saveBtn.type = "submit";
    saveBtn.textContent = "Save Changes";
    saveBtn.style.cssText = "padding: 8px 16px; background: #2e7d32; color: white; border: none; border-radius: 4px; cursor: pointer; font-weight: bold;";
    
    const cancelBtn2 = document.createElement("button");
    cancelBtn2.type = "button";
    cancelBtn2.textContent = "Cancel";
    cancelBtn2.style.cssText = "padding: 8px 16px; background: #757575; color: white; border: none; border-radius: 4px; cursor: pointer;";
    cancelBtn2.onclick = () => {
        jrpdResumeVideoAfterEdit();
        overlay2.remove();
    };
    
    buttonsDiv2.appendChild(cancelBtn2);
    buttonsDiv2.appendChild(saveBtn);
    form.appendChild(buttonsDiv2);
    
    form.onsubmit = (e) => {
        e.preventDefault();
    
        // Prepare form data for POST request (all fields; empty text = delete, unchecked = false/remove)
        // A changed key adds new_key: server renames the entry — fields move to
        // the new key, the old key becomes a remap rule, and rows owned by the
        // old key are rewritten to the new name (bindings re-labeled).
        const newKeyValue = keyInput.value.trim();
        const params = new URLSearchParams();
        params.append('key', songKey);
        params.append('ts', timestamp); // the row we clicked — exact row anchor for rewrites
        if (newKeyValue && newKeyValue !== songKey) {
            params.append('new_key', newKeyValue);
        }
        ["intl", "artist_orig", "artist_intl", "info", "remap"].forEach(k => {
            params.append(k, (fieldInputs[k] ? fieldInputs[k].value.trim() : ""));
        });
        ["discard", "see_artist", "intl_override"].forEach(k => {
            params.append(k, (fieldInputs[k] && fieldInputs[k].checked) ? "1" : "0");
        });
    
        // DEBUG: Log what's being sent
        console.log("JRPD: [DEBUG] Sending update_song_vars request (from results panel)");
        console.log("JRPD: [DEBUG] songKey:", songKey);
        console.log("JRPD: [DEBUG] newKeyValue:", newKeyValue);
        console.log("JRPD: [DEBUG] params:", params.toString());

        reviewFetch(getReviewServerUrl() + '/update_song_vars', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded',
            },
            body: params
        })
        .then(r => r.json())
        .then(res => {
            if (res.status === "ok") {
                if (newKeyValue && newKeyValue !== songKey) {
                    showToast(`Renamed: ${songKey} → ${newKeyValue} (old key now remaps)`, "#2e7d32");
                } else {
                    showToast(`Updated song: ${songKey}`, "#2e7d32");
                }
                // Close modal and refresh the results. Resume only if the
                // edit click was what paused the video in the first place.
                jrpdResumeVideoAfterEdit();
                overlay2.remove();
                reviewLastMtime = 0;
                fetchResultsFile(); // Refresh the results panel to show updated values
            } else {
                showToast("Update failed: " + (res.msg || "unknown error"), "#c62828");
            }
        })
        .catch(e => {
            console.error("JRPD: update_song_vars failed", e);
            showToast("Update failed", "#c62828");
            // The modal closes on this path — restore the pre-edit state.
            jrpdResumeVideoAfterEdit();
            overlay2.remove();
        });
    };
    
    modal2.appendChild(form);
    overlay2.appendChild(modal2);
    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay2);
}