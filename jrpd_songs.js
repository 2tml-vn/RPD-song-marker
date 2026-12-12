/**
 * JRPD Song List Side Panels
 * Unified panel for misidentified, missed, and songs database with color-coded categories
 * @module jrpd_songs
 * @requires jrpd_utils
 * @requires jrpd_state
 */

// NOTE: songListsCache and songListsLoading are defined in jrpd_state.js

function getSongServerUrl() {
    if (typeof getReviewServerUrl === "function") return getReviewServerUrl();
    if (typeof getServerUrl === "function") return getServerUrl();
    if (typeof jrpdGetServerBase === "function") return jrpdGetServerBase();
    const hostname = window.location.hostname;
    return hostname.includes('bilibili.com') ? 'http://192.168.100.108:5000' : 'http://127.0.0.1:5000';
}

function songFetch(url, options) {
    if (typeof reviewFetch === "function") return reviewFetch(url, options);
    if (typeof jrpdFetch === "function") return jrpdFetch(url, options);
    return fetch(url, options);
}

/** How long a cached /song_lists response is reused before refetching. */
const SONGLISTS_FETCH_TTL_MS = 30000;

/** Panel collapse state (persisted in localStorage) */
const PANEL_PREFS_KEY = "jrpd-panel-prefs";
let panelCollapsedState = { unified: false };

/** Category color definitions */
const CATEGORY_COLORS = {
songs: { color: '#2e7d32', border: '#66bb6a', icon: '🎵', name: 'Database' }
};

/**
* Load panel collapse preferences from localStorage.
 * Migrates old format to new unified format if needed.
 * @returns {void}
 */
function loadPanelCollapsePrefs() {
    try {
        const raw = localStorage.getItem(PANEL_PREFS_KEY);
        if (raw) {
            const parsed = JSON.parse(raw);
            // Check if old format (with misident/missed/songs keys)
            if (parsed.misident || parsed.missed || parsed.songs) {
                // Migrate old format to new unified format
                // Use the most collapsed state or default to false
                panelCollapsedState.unified = parsed.misident || parsed.missed || parsed.songs || false;
                
                // Update localStorage with new format
                localStorage.setItem(PANEL_PREFS_KEY, JSON.stringify(panelCollapsedState));
            } else {
                // New format already
                panelCollapsedState = parsed;
            }
        }
    } catch (e) {}
}

/**
 * Save panel collapse preferences to localStorage.
 * @returns {void}
 */
function savePanelCollapsePrefs() {
    try {
        localStorage.setItem(PANEL_PREFS_KEY, JSON.stringify(panelCollapsedState));
    } catch (e) {}
}

/**
 * Create the song list panels if they don't exist.
 * Sets up the unified panel with header, content, and song list.
 * @returns {void}
 */
function createSongListPanels() {
    if (document.getElementById("jrpd-unified-panel")) return;

    loadPanelCollapsePrefs();

    const panelStyle = "position: fixed; top: 80px; width: 400px; height: 60vh; min-width: 250px; min-height: 200px; color: #eee; z-index: 9998; padding: 0; border-radius: 10px; box-shadow: 0 4px 24px rgba(0,0,0,0.6); display: none; flex-direction: column; font-family: Roboto, Arial, sans-serif; border: 1px solid #333; overflow: hidden; resize: none;";

    // Unified Songs Panel
    const unifiedPanel = document.createElement("div");
    unifiedPanel.id = "jrpd-unified-panel";
    unifiedPanel.setAttribute("data-panel-type", "unified");
    unifiedPanel.style.cssText = panelStyle + " background: #1e1e2e;";
    
    const unifiedHeader = createPanelHeader("🎵 All Song Lists", "unified", "#2a2a3e");
    unifiedPanel.appendChild(unifiedHeader);

    const unifiedContent = createPanelContent("unified", "#1e1e2e");
    unifiedPanel.appendChild(unifiedContent);
    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(unifiedPanel);

    // Apply initial collapse state
    applyCollapseState("unified", panelCollapsedState.unified);

    // Restore user-customized size/position (independent of main panel) + enable drag/resize
    restoreUnifiedGeometry();
    enableUnifiedPanelDragResize();
    // Directional resize: drag any edge or corner.
    try {
        if (typeof jrpdEnableDirectionalResize === "function") {
            jrpdEnableDirectionalResize(unifiedPanel, {
                minWidth: 250,
                minHeight: 200,
                onResizeEnd: (r) => {
                    unifiedPanel.dataset.userSized = "1";
                    unifiedPanel.dataset.userMoved = "1";
                    panelCollapsedState.unifiedW = r.width;
                    panelCollapsedState.unifiedH = r.height;
                    panelCollapsedState.unifiedL = r.left;
                    panelCollapsedState.unifiedT = r.top;
                    panelCollapsedState.unifiedSized = true;
                    panelCollapsedState.unifiedMoved = true;
                    savePanelCollapsePrefs();
                }
            });
        }
    } catch (e) {}
}

/**
 * Create a panel header element with title and controls.
 * @param {string} title - The header title text
 * @param {string} panelType - The panel type identifier
 * @param {string} bgColor - Background color for the header
 * @returns {HTMLElement} The header element
 */
function createPanelHeader(title, panelType, bgColor) {
    const header = document.createElement("div");
    header.style.cssText = `font-weight: bold; padding: 8px 12px; border-bottom: 1px solid #333; display: flex; justify-content: space-between; align-items: center; background: ${bgColor}; border-radius: 10px 10px 0 0; cursor: pointer; user-select: none; flex-shrink: 0;`;
    
    const titleSpan = document.createElement("span");
    titleSpan.textContent = title;
    titleSpan.style.fontSize = "12px";
    header.appendChild(titleSpan);

    const controlsGroup = document.createElement("div");
    controlsGroup.style.cssText = "display: flex; gap: 5px; align-items: center;";

    // Collapse/Expand toggle button
    const toggleBtn = document.createElement("button");
    toggleBtn.className = "jrpd-panel-toggle";
    toggleBtn.setAttribute("data-panel-type", panelType);
    toggleBtn.textContent = panelCollapsedState[panelType] ? "▶" : "▼";
    toggleBtn.title = panelCollapsedState[panelType] ? "Expand panel" : "Collapse panel";
    toggleBtn.style.cssText = "padding: 1px 6px; background: #444; color: #ccc; border: none; border-radius: 3px; cursor: pointer; font-size: 10px;";
    toggleBtn.onclick = (e) => {
        e.stopPropagation();
        togglePanelCollapse(panelType);
    };
    controlsGroup.appendChild(toggleBtn);

    // Close button
    const closeBtn = document.createElement("button");
    closeBtn.textContent = "✕";
    closeBtn.style.cssText = "padding: 1px 6px; background: #444; color: #ccc; border: none; border-radius: 3px; cursor: pointer; font-size: 12px;";
    closeBtn.onclick = () => hideSongPanels();
    controlsGroup.appendChild(closeBtn);

    header.appendChild(controlsGroup);
    
    // Double-click header to toggle collapse
    header.ondblclick = () => togglePanelCollapse(panelType);
    
    return header;
}

/**
 * Create panel content with search, list, and category legend.
 * @param {string} panelType - The panel type identifier
 * @param {string} bgColor - Background color for the content
 * @returns {HTMLElement} The content element
 */
function createPanelContent(panelType, bgColor) {
    const content = document.createElement("div");
    content.className = "jrpd-panel-content";
    content.style.cssText = "display: flex; flex-direction: column; flex-grow: 1; overflow: hidden;";

    const search = document.createElement("input");
    search.id = `jrpd-${panelType}-search`;
    search.type = "text";
    search.placeholder = "Search all song lists...";
    search.style.cssText = `width: 100%; box-sizing: border-box; padding: 6px 8px; margin: 0; background: ${bgColor}; color: white; border: none; border-bottom: 1px solid #333; font-size: 12px;`;
    search.addEventListener("input", () => filterSongPanel(search.value));
    content.appendChild(search);

    const list = document.createElement("div");
    list.id = `jrpd-${panelType}-list`;
    list.style.cssText = "overflow-y: auto; flex-grow: 1; padding: 6px 8px;";
    content.appendChild(list);

    // Add category legend
    const legend = document.createElement("div");
    legend.className = "jrpd-category-legend";
    legend.style.cssText = "padding: 8px; background: #151520; border-top: 1px solid #333; font-size: 10px; display: flex; justify-content: space-around; flex-shrink: 0;";
    
    Object.entries(CATEGORY_COLORS).forEach(([cat, info]) => {
        const legendItem = document.createElement("div");
        legendItem.style.cssText = "display: flex; align-items: center; gap: 4px; color: #aaa;";
        
        const iconSpan = document.createElement("span");
        iconSpan.textContent = info.icon;
        iconSpan.style.color = info.color;
        legendItem.appendChild(iconSpan);
        
        const nameSpan = document.createElement("span");
        nameSpan.textContent = info.name;
        legendItem.appendChild(nameSpan);
        
        legend.appendChild(legendItem);
    });
    
    content.appendChild(legend);

    return content;
}

/**
 * Toggle panel collapse state.
 * @param {string} panelType - The panel type to toggle
 * @returns {void}
 */
function togglePanelCollapse(panelType) {
    panelCollapsedState[panelType] = !panelCollapsedState[panelType];
    savePanelCollapsePrefs();
    applyCollapseState(panelType, panelCollapsedState[panelType]);
    positionSongPanels();
}

/**
 * Apply collapse state to a panel.
 * @param {string} panelType - The panel type
 * @param {boolean} collapsed - Whether the panel should be collapsed
 * @returns {void}
 */
function applyCollapseState(panelType, collapsed) {
    const panel = document.getElementById(`jrpd-${panelType}-panel`);
    if (!panel) return;

    const content = panel.querySelector(".jrpd-panel-content");
    const toggleBtn = panel.querySelector(".jrpd-panel-toggle");

    if (collapsed) {
        if (content) content.style.display = "none";
        panel.style.height = "auto";
        panel.style.minHeight = "unset";
        if (toggleBtn) {
            toggleBtn.textContent = "▶";
            toggleBtn.title = "Expand panel";
        }
        // Collapsed = header only: vertical resize is meaningless, keep e/w.
        panel.querySelectorAll(".jrpd-resize-handle").forEach((h) => {
            const d = h.getAttribute("data-dir") || "";
            h.style.display = (d.indexOf("n") !== -1 || d.indexOf("s") !== -1) ? "none" : "";
        });
    } else {
        if (content) content.style.display = "flex";
        // Restore user-resized height when available, else default.
        const savedH = panelCollapsedState.unifiedH;
        panel.style.height = (panel.dataset.userSized === "1" && savedH) ? savedH + "px" : "60vh";
        panel.style.minHeight = "200px";
        if (toggleBtn) {
            toggleBtn.textContent = "▼";
            toggleBtn.title = "Collapse panel";
        }
        panel.querySelectorAll(".jrpd-resize-handle").forEach((h) => { h.style.display = ""; });
    }
}

/**
 * Restore saved geometry (size/position) for the unified panel.
 * @returns {void}
 */
function restoreUnifiedGeometry() {
    const panel = document.getElementById("jrpd-unified-panel");
    if (!panel) return;
    try {
        if (panelCollapsedState.unifiedW) panel.style.width = panelCollapsedState.unifiedW + "px";
        if (panelCollapsedState.unifiedH && !panelCollapsedState.unified) panel.style.height = panelCollapsedState.unifiedH + "px";
        if (panelCollapsedState.unifiedMoved && panelCollapsedState.unifiedL != null && panelCollapsedState.unifiedT != null) {
            panel.style.left = panelCollapsedState.unifiedL + "px";
            panel.style.top = panelCollapsedState.unifiedT + "px";
            panel.style.right = "auto";
            panel.dataset.userMoved = "1";
        }
        if (panelCollapsedState.unifiedSized) panel.dataset.userSized = "1";
    } catch (e) {}
}

/**
 * Enable drag + independent resize persistence for the unified panel.
 * Size/position are stored separately from the main results panel.
 * @returns {void}
 */
function enableUnifiedPanelDragResize() {
    const panel = document.getElementById("jrpd-unified-panel");
    if (!panel || panel.dataset.dragInit === "1") return;
    panel.dataset.dragInit = "1";
    const header = panel.querySelector("div");
    if (!header) return;

    let isDragging = false, dragOffX = 0, dragOffY = 0;
    header.addEventListener("mousedown", (e) => {
        if (e.target.tagName === "BUTTON") return;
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
        if (!isDragging) return;
        isDragging = false;
        header.style.cursor = "pointer";
        panel.dataset.userMoved = "1";
        panelCollapsedState.unifiedL = panel.offsetLeft;
        panelCollapsedState.unifiedT = panel.offsetTop;
        panelCollapsedState.unifiedMoved = true;
        savePanelCollapsePrefs();
    });

    let resizeTimer = null;
    if (typeof ResizeObserver !== "undefined") {
        new ResizeObserver(() => {
            if (panel.style.display === "none") return;
            if (resizeTimer) clearTimeout(resizeTimer);
            resizeTimer = setTimeout(() => {
                const w = panel.offsetWidth;
                const h = panel.offsetHeight;
                if (w > 0 && h > 0 && !panelCollapsedState.unified) {
                    panel.dataset.userSized = "1";
                    panelCollapsedState.unifiedW = w;
                    panelCollapsedState.unifiedH = h;
                    panelCollapsedState.unifiedSized = true;
                    savePanelCollapsePrefs();
                }
            }, 400);
        }).observe(panel);
    }
}

/**
 * Position the song panels relative to the results panel.
 * Respects user-customized position/size: auto-placement only applies
 * until the user manually drags or resizes the panel.
 * @returns {void}
 */
function positionSongPanels() {
    const resultsPanel = document.getElementById("jrpd-results-panel");
    const unifiedPanel = document.getElementById("jrpd-unified-panel");
    if (!resultsPanel || !unifiedPanel) return;

    const userMoved = unifiedPanel.dataset.userMoved === "1" || panelCollapsedState.unifiedMoved;
    const userSized = unifiedPanel.dataset.userSized === "1" || panelCollapsedState.unifiedSized;
    if (userMoved && userSized) return;

    const rRect = resultsPanel.getBoundingClientRect();
    const panelW = panelCollapsedState.unifiedW || 400;
    const gap = 10;

    const isCollapsed = panelCollapsedState["unified"];
    const width = isCollapsed ? unifiedPanel.offsetWidth : panelW;

    if (!userMoved) {
        // Position to left of results panel if space permits, else to right
        let leftPos = rRect.left - gap - width;
        if (leftPos < 10) {
            leftPos = rRect.right + gap;
        }

        unifiedPanel.style.top = Math.max(10, rRect.top) + "px";
        unifiedPanel.style.left = leftPos + "px";
        unifiedPanel.style.right = "auto";
    }

    if (!isCollapsed && !userSized) {
        unifiedPanel.style.height = rRect.height + "px";
    }
}

/**
 * Show the song panels for a specific timestamp.
 * @param {string} ts - The timestamp being reviewed
 * @returns {void}
 */
function showSongPanels(ts) {
    reviewSelectedTs = ts;
    createSongListPanels();

    const unifiedPanel = document.getElementById("jrpd-unified-panel");
    if (unifiedPanel) unifiedPanel.style.display = "flex";
    positionSongPanels();

    if (songListsCache) populateSongPanels(songListsCache);

    // Refetch only when the cache is missing or stale — the fetch otherwise
    // fires on every open and re-renders the whole list when it lands
    // (double render per open). Mutating flows (add/edit song) invalidate
    // the cache to force a fresh fetch.
    const isStale = Date.now() - songListsFetchedAt > SONGLISTS_FETCH_TTL_MS;
    if (!songListsCache || (!songListsLoading && isStale)) {
        songListsLoading = true;
        songFetch(`${getSongServerUrl()}/song_lists`)
            .then(r => r.json())
            .then(data => {
                songListsCache = data;
                songListsFetchedAt = Date.now();
                songListsLoading = false;
                populateSongPanels(data);
            })
            .catch(e => {
                console.error("JRPD: Failed to fetch song_lists", e);
                songListsLoading = false;
            });
    }
}

/**
 * Hide all song panels and clear selection.
 * @returns {void}
 */
function hideSongPanels() {
    reviewSelectedTs = null;
    const unifiedPanel = document.getElementById("jrpd-unified-panel");
    if (unifiedPanel) unifiedPanel.style.display = "none";

    // Deliberately keep the search text and rendered list: reopening the
    // panel skips the re-render, so the input must stay in sync with the
    // (possibly filtered) list that is still in the DOM. Clearing the input
    // via typing fires filterSongPanel and restores the full list.

    const list = document.getElementById("jrpd-results-list");
    if (list) {
        list.querySelectorAll("[data-result-row]").forEach(row => {
            row.style.outline = "none";
        });
    }
}

/**
 * Filter the song panel by search text.
 * @param {string} searchText - The search text to filter by
 * @returns {void}
 */
function filterSongPanel(searchText) {
    if (!songListsCache) return;
    
    const search = (searchText || "").toLowerCase();
    const list = document.getElementById("jrpd-unified-list");
    if (!list) return;
    
    // All songs come from the songs.json database
    const allSongs = (songListsCache.songs || []).map(s => ({...s, category: 'songs'}));
    
    // Filter by display name and category text
    const filtered = allSongs.filter(song => {
        const catInfo = CATEGORY_COLORS[song.category];
        const searchableText = `${song.display} ${catInfo.icon} ${catInfo.name}`.toLowerCase();
        return searchableText.includes(search);
    });
    
    const fragment = document.createDocumentFragment();
    filtered.forEach(song => {
        fragment.appendChild(createSongItem(song));
    });
    list.textContent = "";
    list.appendChild(fragment);
}

/**
 * Populate the song panels with data from the server.
 * @param {Object} data - The song lists data containing the songs array
 * @param {Array} [data.songs] - Array of songs from database
 * @returns {void}
 */
function populateSongPanels(data) {
    const unifiedList = document.getElementById("jrpd-unified-list");
    const unifiedSearch = document.getElementById("jrpd-unified-search");
    if (!unifiedList) return;

    // All songs come from the songs.json database
    const allSongs = (data.songs || []).map(s => ({...s, category: 'songs'}));

    // Skip the rebuild when the panel already shows this exact data —
    // rebuilding hundreds of song items on every open causes visible lag.
    const dataJson = JSON.stringify(allSongs);
    if (songListsRenderedJson === dataJson && unifiedList.childElementCount > 0) return;
    songListsRenderedJson = dataJson;

    if (unifiedSearch) unifiedSearch.value = "";

    const fragment = document.createDocumentFragment();
    allSongs.forEach(song => {
        fragment.appendChild(createSongItem(song));
    });
    unifiedList.textContent = "";
    unifiedList.appendChild(fragment);
}

/**
 * Create a song item element for the list.
 * @param {Object} song - The song data
 * @param {string} song.key - The song key
 * @param {string} song.display - The display name
 * @param {string} [song.intl] - International name
 * @param {string} [song.artist_orig] - Original artist
 * @param {string} [song.artist_intl] - International artist
 * @param {string} song.category - The category (misident, missed, songs)
 * @returns {HTMLElement} The song item element
 */
function createSongItem(song) {
    const catInfo = CATEGORY_COLORS[song.category] || CATEGORY_COLORS['songs'];
    const item = document.createElement("div");
    item.style.cssText = `padding: 5px 8px; margin-bottom: 2px; background: rgba(255,255,255,0.05); cursor: pointer; border-radius: 4px; font-size: 11px; word-break: break-word; white-space: normal; transition: background 0.15s; display: flex; align-items: center; gap: 6px; border-left: 3px solid ${catInfo.color};`;
    
    // Category indicator badge
    const badgeSpan = document.createElement("span");
    badgeSpan.textContent = catInfo.icon;
    badgeSpan.style.cssText = `flex-shrink: 0; font-size: 12px; color: ${catInfo.color};`;
    item.appendChild(badgeSpan);
    
    const contentDiv = document.createElement("div");
    contentDiv.textContent = song.display;
    contentDiv.title = song.display;
    contentDiv.style.flexGrow = "1";
    item.appendChild(contentDiv);
    
    // Add edit button
    const editBtn = document.createElement("button");
    editBtn.textContent = "✏️";
    editBtn.title = "Edit song variables";
    editBtn.style.cssText = "padding: 2px 4px; background: #444; color: #ccc; border: none; border-radius: 3px; cursor: pointer; font-size: 10px; flex-shrink: 0;";
    editBtn.onclick = (e) => {
        e.stopPropagation(); // Prevent triggering the main click event
        showEditSongForm(song.key, song.display, song.intl, song.artist_orig, song.artist_intl);
    };
    item.appendChild(editBtn);
    
    item.onmouseover = () => {
        item.style.background = `rgba(255,255,255,0.12)`;
        editBtn.style.background = "#555";
    };
    item.onmouseout = () => {
        item.style.background = "rgba(255,255,255,0.05)";
        editBtn.style.background = "#444";
    };
    item.onclick = () => {
        if (!reviewSelectedTs) return;

        let oldSong = "";
        const selectedRow = document.querySelector(`[data-result-row][data-row-ts="${reviewSelectedTs}"]`);
        if (selectedRow) {
            const songSpan = selectedRow.querySelector(".songContainer span[title]");
            if (songSpan) oldSong = songSpan.textContent.trim();
        }

        const capturedTs = reviewSelectedTs;
        const encodedTs = encodeURIComponent(capturedTs);
        const encodedSong = encodeURIComponent(song.display);
        const encodedOldSong = encodeURIComponent(oldSong);
        songFetch(`${getSongServerUrl()}/update_result?ts=${encodedTs}&song=${encodedSong}&old_song=${encodedOldSong}`)
        .then(r => r.json())
        .then(res => {
            if (res.replaced) {
                showToast(`${capturedTs} → ${song.display}`, "#2e7d32");
                // Assigning a song is an explicit fix: clear any manual-review flag
                if (typeof unflagRow === "function") unflagRow(capturedTs);
                // Try incremental update first (no flicker)
                const updated = updateSingleResultRow(capturedTs, song.display);
                if (!updated) {
                    // Fallback to full re-render if incremental update failed
                    reviewLastMtime = 0;
                    fetchResultsFile();
                }
                // Song assigned: close the panel
                hideSongPanels();
            } else {
                showToast("Replace failed — timestamp not found", "#c62828");
            }
        })
        .catch(e => {
            console.error("JRPD: update_result failed", e);
            showToast("Replace failed", "#c62828");
        });
    };
    return item;
}

/**
 * Show the edit song form modal.
 * @param {string} songKey - The song key to edit
 * @param {string} songDisplay - The display name
 * @param {string} [songIntl] - International name
 * @param {string} [songArtistOrig] - Original artist
 * @param {string} [songArtistIntl] - International artist
 * @returns {void}
 */
async function showEditSongForm(songKey, songDisplay, songIntl, songArtistOrig, songArtistIntl) {
    // Fetch full record so all possible fields are available (fallback to passed params)
    let songData = {};
    try {
        const resp = await songFetch(`${getSongServerUrl()}/get_song_data?key=${encodeURIComponent(songKey)}`);
        if (resp.ok) songData = await resp.json();
    } catch (e) {
        console.warn("JRPD: get_song_data failed, using cached values", e);
    }
    if (!songData.intl) songData.intl = songIntl || "";
    if (!songData.artist_orig) songData.artist_orig = songArtistOrig || "";
    if (!songData.artist_intl) songData.artist_intl = songArtistIntl || "";

    // Create overlay modal for editing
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
    const buttonsDiv = document.createElement("div");
    buttonsDiv.style.cssText = "display: flex; gap: 10px; justify-content: flex-end;";
    
    const saveBtn = document.createElement("button");
    saveBtn.type = "submit";
    saveBtn.textContent = "Save Changes";
    saveBtn.style.cssText = "padding: 8px 16px; background: #2e7d32; color: white; border: none; border-radius: 4px; cursor: pointer; font-weight: bold;";
    
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "Cancel";
    cancelBtn.style.cssText = "padding: 8px 16px; background: #757575; color: white; border: none; border-radius: 4px; cursor: pointer;";
    cancelBtn.onclick = () => {
        overlay.remove();
    };
    
    buttonsDiv.appendChild(cancelBtn);
    buttonsDiv.appendChild(saveBtn);
    form.appendChild(buttonsDiv);
    
    form.onsubmit = (e) => {
        e.preventDefault();
    
        // Prepare form data for POST request (all fields; empty text = delete, unchecked = false/remove)
        // A changed key adds new_key: server renames the entry — fields move to
        // the new key, the old key becomes a remap rule, and rows owned by the
        // old key are rewritten to the new name (bindings re-labeled).
        const newKeyValue = keyInput.value.trim();
        const params = new URLSearchParams();
        params.append('key', songKey);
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
        console.log("JRPD: [DEBUG] Sending update_song_vars request");
        console.log("JRPD: [DEBUG] songKey:", songKey);
        console.log("JRPD: [DEBUG] newKeyValue:", newKeyValue);
        console.log("JRPD: [DEBUG] params:", params.toString());
    
        songFetch(`${getSongServerUrl()}/update_song_vars`, {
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
                // Close modal and refresh the song lists
                overlay.remove();
                // Refresh the song lists to show updated values
                if (songListsCache) {
                    // Capture current search value before refresh
                    const searchInput = document.getElementById("jrpd-unified-search");
                    const currentSearch = searchInput ? searchInput.value : "";
                    
                    // Clear cache to force refresh
                    songListsCache = null;
                    songListsFetchedAt = 0;
                    songFetch(`${getSongServerUrl()}/song_lists`)
                    .then(r => r.json())
                    .then(data => {
                        songListsCache = data;
                        songListsFetchedAt = Date.now();
                        // Re-apply search filter instead of clearing
                        if (currentSearch) {
                            filterSongPanel(currentSearch);
                        } else {
                            populateSongPanels(data);
                        }
                    })
                    .catch(e => console.error("JRPD: Failed to refresh song_lists", e));
                }
            } else {
                showToast("Update failed: " + (res.msg || "unknown error"), "#c62828");
            }
        })
        .catch(e => {
            console.error("JRPD: update_song_vars failed", e);
            showToast("Update failed", "#c62828");
            overlay.remove();
        });
    };
    
    modal.appendChild(form);
    overlay.appendChild(modal);
    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay);
}

/**
 * Open the MusicBrainz lookup dialog for a song edit form.
 *
 * Searches MusicBrainz through the local server, lets the user pick a
 * recording and map any returned value onto the form's text inputs. Nothing
 * is written to songs.json here: Apply fills the parent form, and the
 * parent's "Save Changes" button commits the values through
 * /update_song_vars (including its rename / row-rewrite logic).
 *
 * Defined here but also called from jrpd_results.js's row edit modal — both
 * scripts are loaded before any click can happen, so the global resolves.
 *
 * @param {string} songKey - key being edited
 * @param {Object} songData - current songs.json entry
 * @param {Object} fieldInputs - {intl, artist_orig, artist_intl, info, remap} inputs
 * @returns {void}
 */
function openMusicBrainzLookup(songKey, songData, fieldInputs) {
    const serverBase = getSongServerUrl();
    const targets = [
        {key: "intl", label: "International Name"},
        {key: "artist_orig", label: "Original Artist"},
        {key: "artist_intl", label: "International Artist"},
        {key: "info", label: "Info"},
        {key: "remap", label: "Remap to"},
    ];
    let mappingRows = [];

    const overlay = document.createElement("div");
    overlay.className = "jrpd-modal-overlay jrpd-mbz-overlay";
    overlay.style.cssText = "position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.75); z-index: 10001; display: flex; align-items: center; justify-content: center;";

    const modal = document.createElement("div");
    modal.style.cssText = "background: #22223a; color: #eee; padding: 18px; border-radius: 10px; width: 640px; max-width: 92vw; max-height: 86vh; overflow-y: auto; box-shadow: 0 4px 30px rgba(0,0,0,0.9);";

    const title = document.createElement("h3");
    title.textContent = `MusicBrainz Lookup — ${songKey}`;
    title.style.cssText = "margin: 0 0 6px; color: #82b1ff; font-size: 15px; word-break: break-word;";
    modal.appendChild(title);

    const hint = document.createElement("div");
    hint.textContent = "Search a recording, pick one, then map returned values to the song's fields. Apply fills the edit form; press Save Changes to store them in songs.json.";
    hint.style.cssText = "color: #aaa; font-size: 11px; margin-bottom: 12px; line-height: 1.4;";
    modal.appendChild(hint);

    const searchRow = document.createElement("div");
    searchRow.style.cssText = "display: flex; gap: 6px; align-items: center; margin-bottom: 8px; flex-wrap: wrap;";
    const titleInput = document.createElement("input");
    titleInput.type = "text";
    titleInput.value = songKey || "";
    titleInput.placeholder = "Song title";
    titleInput.style.cssText = "flex: 2 1 220px; min-width: 140px; padding: 6px; background: #333; color: #fff; border: 1px solid #555; border-radius: 4px; box-sizing: border-box; font-size: 12px;";
    const artistInput = document.createElement("input");
    artistInput.type = "text";
    artistInput.value = (songData && (songData.artist_orig || songData.artist_intl)) || "";
    artistInput.placeholder = "Artist (optional)";
    artistInput.style.cssText = "flex: 1 1 150px; min-width: 120px; padding: 6px; background: #333; color: #fff; border: 1px solid #555; border-radius: 4px; box-sizing: border-box; font-size: 12px;";
    const limitSelect = document.createElement("select");
    [5, 10, 20].forEach(n => {
        const opt = document.createElement("option");
        opt.value = String(n);
        opt.textContent = `${n} results`;
        limitSelect.appendChild(opt);
    });
    limitSelect.value = "10";
    limitSelect.style.cssText = "padding: 6px; background: #333; color: #fff; border: 1px solid #555; border-radius: 4px; font-size: 12px;";
    const searchBtn = document.createElement("button");
    searchBtn.type = "button";
    searchBtn.textContent = "🔍 Search";
    searchBtn.style.cssText = "padding: 6px 12px; background: #1565c0; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 12px;";
    searchRow.append(titleInput, artistInput, limitSelect, searchBtn);
    modal.appendChild(searchRow);

    const statusDiv = document.createElement("div");
    statusDiv.style.cssText = "font-size: 11px; color: #aaa; margin-bottom: 8px; min-height: 15px;";
    modal.appendChild(statusDiv);

    function setStatus(text, isError) {
        statusDiv.textContent = text || "";
        statusDiv.style.color = isError ? "#ff8a80" : "#aaa";
    }

    const resultsDiv = document.createElement("div");
    resultsDiv.style.cssText = "max-height: 190px; overflow-y: auto; margin-bottom: 10px; border: 1px solid #444; border-radius: 4px; padding: 4px; background: rgba(0,0,0,0.2);";
    modal.appendChild(resultsDiv);

    const mappingDiv = document.createElement("div");
    modal.appendChild(mappingDiv);

    const buttonsDiv = document.createElement("div");
    buttonsDiv.style.cssText = "display: flex; gap: 8px; justify-content: flex-end; margin-top: 12px;";
    const applyBtn = document.createElement("button");
    applyBtn.type = "button";
    applyBtn.textContent = "Apply to form";
    applyBtn.disabled = true;
    applyBtn.style.cssText = "padding: 7px 14px; background: #2e7d32; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; font-weight: bold;";
    applyBtn.onclick = () => {
        let changed = 0;
        mappingRows.forEach(row => {
            const val = (row.input.value || "").trim();
            if (!val || !fieldInputs || !fieldInputs[row.key]) return;
            if (fieldInputs[row.key].value !== val) changed++;
            fieldInputs[row.key].value = val;
        });
        if (!changed) {
            setStatus("Nothing applied — pick at least one value.", true);
            return;
        }
        // The parent modal hides empty fields inside a <details>; reveal it
        // so the newly filled inputs are actually visible.
        const anyInput = targets.map(d => fieldInputs && fieldInputs[d.key]).find(Boolean);
        const parentOverlay = anyInput && anyInput.closest(".jrpd-modal-overlay");
        if (parentOverlay) {
            parentOverlay.querySelectorAll("details").forEach(d => { d.open = true; });
        }
        overlay.remove();
        showToast(`Applied ${changed} field(s) — click Save Changes to store in songs.json`, "#2e7d32");
    };
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "Close";
    closeBtn.style.cssText = "padding: 7px 14px; background: #757575; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 12px;";
    closeBtn.onclick = () => overlay.remove();
    buttonsDiv.append(closeBtn, applyBtn);
    modal.appendChild(buttonsDiv);

    function createResultRow(rec) {
        const row = document.createElement("div");
        row.style.cssText = "padding: 6px 8px; margin-bottom: 4px; background: rgba(255,255,255,0.05); border: 1px solid #444; border-radius: 4px; cursor: pointer; font-size: 11px;";
        const main = document.createElement("div");
        main.textContent = `${rec.title || "(untitled)"}${rec.disambiguation ? " — " + rec.disambiguation : ""}${rec.score ? "  [" + rec.score + "]" : ""}`;
        main.style.cssText = "font-weight: bold; color: #ddd; word-break: break-word;";
        row.appendChild(main);
        const sub = document.createElement("div");
        // artist_credit preserves MusicBrainz's own join phrases and spacing;
        // older/cached payloads only have the flat artists array.
        const artists = rec.artist_credit || (rec.artists || []).join(", ");
        const releases = (rec.releases || []).slice(0, 3).join(" / ");
        sub.textContent = [
            artists ? "Artist: " + artists : "",
            releases ? "Release: " + releases : "",
            rec.release_date || "",
        ].filter(Boolean).join(" • ");
        sub.style.cssText = "color: #aaa; margin-top: 2px; word-break: break-word;";
        row.appendChild(sub);
        row.onclick = () => showMapping(rec);
        return row;
    }

    async function showMapping(rec) {
        mappingDiv.textContent = "";
        mappingRows = [];
        applyBtn.disabled = true;
        setStatus(`Loading details for "${rec.title}"…`);
        try {
            const resp = await songFetch(`${serverBase}/musicbrainz_detail?id=${encodeURIComponent(rec.id)}`);
            const data = await resp.json();
            if (!data.ok) {
                setStatus(data.error || "Detail lookup failed", true);
                return;
            }
            const values = data.fields || [];
            if (!values.length) {
                setStatus("No mappable fields were returned for this recording.", true);
                return;
            }
            setStatus(`Map values from "${rec.title}" to the fields below, then click Apply.`);

            const table = document.createElement("div");
            table.style.cssText = "display: flex; flex-direction: column; gap: 6px; border-top: 1px solid #444; padding-top: 10px;";
            targets.forEach(def => {
                const wrap = document.createElement("div");
                wrap.style.cssText = "display: grid; grid-template-columns: 140px minmax(0,1fr) minmax(0,1fr); gap: 6px; align-items: center; font-size: 11px;";
                const lab = document.createElement("label");
                lab.textContent = def.label;
                lab.style.cssText = "color: #82b1ff;";
                const select = document.createElement("select");
                select.style.cssText = "width: 100%; padding: 4px; background: #333; color: #fff; border: 1px solid #555; border-radius: 3px; font-size: 11px;";
                const blank = document.createElement("option");
                blank.value = "";
                blank.textContent = "— leave unchanged —";
                select.appendChild(blank);
                values.forEach((f, idx) => {
                    const opt = document.createElement("option");
                    opt.value = String(idx);
                    opt.textContent = `${f.label}: ${f.value}`;
                    if (f.path) opt.title = f.path;
                    select.appendChild(opt);
                });
                const input = document.createElement("input");
                input.type = "text";
                input.placeholder = "Value (editable)";
                input.style.cssText = "width: 100%; box-sizing: border-box; padding: 4px; background: #333; color: #fff; border: 1px solid #555; border-radius: 3px; font-size: 11px;";
                const current = fieldInputs && fieldInputs[def.key] ? fieldInputs[def.key].value : "";
                if (current) input.title = `Current value: ${current}`;
                select.onchange = () => {
                    if (select.value === "") {
                        input.value = "";
                        return;
                    }
                    const picked = values[Number(select.value)];
                    input.value = picked ? picked.value : "";
                };
                wrap.append(lab, select, input);
                table.appendChild(wrap);
                mappingRows.push({key: def.key, select, input});
            });
            mappingDiv.appendChild(table);
            applyBtn.disabled = false;
        } catch (e) {
            console.error("JRPD: MusicBrainz detail failed", e);
            setStatus("Detail lookup failed: " + (e && e.message ? e.message : e), true);
        }
    }

    searchBtn.onclick = async () => {
        const q = titleInput.value.trim();
        if (!q) {
            setStatus("Enter a song title to search.", true);
            return;
        }
        searchBtn.disabled = true;
        resultsDiv.textContent = "";
        mappingDiv.textContent = "";
        mappingRows = [];
        applyBtn.disabled = true;
        setStatus("Searching MusicBrainz…");
        try {
            const params = new URLSearchParams();
            params.append('q', q);
            const artist = artistInput.value.trim();
            if (artist) params.append('artist', artist);
            params.append('limit', limitSelect.value);
            const resp = await songFetch(`${serverBase}/musicbrainz_search?${params.toString()}`);
            const data = await resp.json();
            if (!data.ok) {
                setStatus(data.error || "Search failed", true);
                return;
            }
            const results = data.results || [];
            if (!results.length) {
                setStatus("No recordings found. Try another title or clear the artist.", true);
                return;
            }
            setStatus(`${results.length} recording(s) found — select one to choose fields.`);
            results.forEach(rec => resultsDiv.appendChild(createResultRow(rec)));
        } catch (e) {
            console.error("JRPD: MusicBrainz search failed", e);
            setStatus("Search failed: " + (e && e.message ? e.message : e), true);
        } finally {
            searchBtn.disabled = false;
        }
    };

    overlay.appendChild(modal);
    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay);
}

/**
 * Open the songs.json lookup dialog for a song edit form.
 *
 * Searches existing songs.json entries through the local server, lets the
 * user pick an entry, and map any of its values — including the entry's key
 * itself — onto the form's text inputs (Song Key included, so a key can be
 * filled in for a rename). Nothing is written here: Apply fills the parent
 * form, and the parent's "Save Changes" button commits the values through
 * /update_song_vars (including its rename / row-rewrite logic).
 *
 * Like openMusicBrainzLookup, this is a global also called from
 * jrpd_results.js's row edit modal.
 *
 * @param {string} songKey - key being edited
 * @param {Object} songData - current songs.json entry
 * @param {Object} fieldInputs - {intl, artist_orig, artist_intl, info, remap} inputs
 * @param {HTMLInputElement} [keyInput] - the form's Song Key input (rename target)
 * @returns {void}
 */
function openSongsJsonLookup(songKey, songData, fieldInputs, keyInput) {
    const serverBase = getSongServerUrl();
    const targets = [
        {key: "__song_key__", label: "Song Key"},
        {key: "intl", label: "International Name"},
        {key: "artist_orig", label: "Original Artist"},
        {key: "artist_intl", label: "International Artist"},
        {key: "info", label: "Info"},
        {key: "remap", label: "Remap to"},
    ];
    let mappingRows = [];

    function targetInput(def) {
        return def.key === "__song_key__" ? (keyInput || null) : (fieldInputs && fieldInputs[def.key]);
    }

    const overlay = document.createElement("div");
    overlay.className = "jrpd-modal-overlay jrpd-songs-search-overlay";
    overlay.style.cssText = "position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.75); z-index: 10001; display: flex; align-items: center; justify-content: center;";

    const modal = document.createElement("div");
    modal.style.cssText = "background: #22223a; color: #eee; padding: 18px; border-radius: 10px; width: 640px; max-width: 92vw; max-height: 86vh; overflow-y: auto; box-shadow: 0 4px 30px rgba(0,0,0,0.9);";

    const title = document.createElement("h3");
    title.textContent = `songs.json Lookup — ${songKey}`;
    title.style.cssText = "margin: 0 0 6px; color: #82b1ff; font-size: 15px; word-break: break-word;";
    modal.appendChild(title);

    const hint = document.createElement("div");
    hint.textContent = "Search songs.json, pick an entry, then map its values (or its key itself) to the song's fields. Apply fills the edit form; press Save Changes to store them in songs.json.";
    hint.style.cssText = "color: #aaa; font-size: 11px; margin-bottom: 12px; line-height: 1.4;";
    modal.appendChild(hint);

    const searchRow = document.createElement("div");
    searchRow.style.cssText = "display: flex; gap: 6px; align-items: center; margin-bottom: 8px; flex-wrap: wrap;";
    const queryInput = document.createElement("input");
    queryInput.type = "text";
    queryInput.value = songKey || "";
    queryInput.placeholder = "Search key, intl, artist, remap…";
    queryInput.style.cssText = "flex: 2 1 220px; min-width: 140px; padding: 6px; background: #333; color: #fff; border: 1px solid #555; border-radius: 4px; box-sizing: border-box; font-size: 12px;";
    const limitSelect = document.createElement("select");
    [10, 20, 50].forEach(n => {
        const opt = document.createElement("option");
        opt.value = String(n);
        opt.textContent = `${n} results`;
        limitSelect.appendChild(opt);
    });
    limitSelect.value = "20";
    limitSelect.style.cssText = "padding: 6px; background: #333; color: #fff; border: 1px solid #555; border-radius: 4px; font-size: 12px;";
    const searchBtn = document.createElement("button");
    searchBtn.type = "button";
    searchBtn.textContent = "🔍 Search";
    searchBtn.style.cssText = "padding: 6px 12px; background: #6a1b9a; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 12px;";
    searchRow.append(queryInput, limitSelect, searchBtn);
    modal.appendChild(searchRow);

    const statusDiv = document.createElement("div");
    statusDiv.style.cssText = "font-size: 11px; color: #aaa; margin-bottom: 8px; min-height: 15px;";
    modal.appendChild(statusDiv);

    function setStatus(text, isError) {
        statusDiv.textContent = text || "";
        statusDiv.style.color = isError ? "#ff8a80" : "#aaa";
    }

    const resultsDiv = document.createElement("div");
    resultsDiv.style.cssText = "max-height: 190px; overflow-y: auto; margin-bottom: 10px; border: 1px solid #444; border-radius: 4px; padding: 4px; background: rgba(0,0,0,0.2);";
    modal.appendChild(resultsDiv);

    const mappingDiv = document.createElement("div");
    modal.appendChild(mappingDiv);

    const buttonsDiv = document.createElement("div");
    buttonsDiv.style.cssText = "display: flex; gap: 8px; justify-content: flex-end; margin-top: 12px;";
    const applyBtn = document.createElement("button");
    applyBtn.type = "button";
    applyBtn.textContent = "Apply to form";
    applyBtn.disabled = true;
    applyBtn.style.cssText = "padding: 7px 14px; background: #2e7d32; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; font-weight: bold;";
    applyBtn.onclick = () => {
        let changed = 0;
        mappingRows.forEach(row => {
            const val = (row.input.value || "").trim();
            const input = targetInput(row.def);
            if (!val || !input) return;
            if (input.value !== val) changed++;
            input.value = val;
        });
        if (!changed) {
            setStatus("Nothing applied — pick at least one value.", true);
            return;
        }
        // The parent modal hides empty fields inside a <details>; reveal it
        // so the newly filled inputs are actually visible.
        const anyInput = targets.map(targetInput).find(Boolean);
        const parentOverlay = anyInput && anyInput.closest(".jrpd-modal-overlay");
        if (parentOverlay) {
            parentOverlay.querySelectorAll("details").forEach(d => { d.open = true; });
        }
        overlay.remove();
        showToast(`Applied ${changed} field(s) — click Save Changes to store in songs.json`, "#2e7d32");
    };
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "Close";
    closeBtn.style.cssText = "padding: 7px 14px; background: #757575; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 12px;";
    closeBtn.onclick = () => overlay.remove();
    buttonsDiv.append(closeBtn, applyBtn);
    modal.appendChild(buttonsDiv);

    function createResultRow(entry) {
        const row = document.createElement("div");
        row.style.cssText = "padding: 6px 8px; margin-bottom: 4px; background: rgba(255,255,255,0.05); border: 1px solid #444; border-radius: 4px; cursor: pointer; font-size: 11px;";
        const main = document.createElement("div");
        main.textContent = entry.key || "(no key)";
        main.style.cssText = "font-weight: bold; color: #ddd; word-break: break-word;";
        row.appendChild(main);
        const sub = document.createElement("div");
        sub.textContent = (entry.fields || [])
            .filter(f => f.path !== "key")
            .map(f => `${f.label}: ${f.value}`)
            .join(" • ");
        sub.style.cssText = "color: #aaa; margin-top: 2px; word-break: break-word;";
        row.appendChild(sub);
        row.onclick = () => showMapping(entry);
        return row;
    }

    function showMapping(entry) {
        mappingDiv.textContent = "";
        mappingRows = [];
        applyBtn.disabled = true;
        const values = (entry.fields || []).slice();
        // Defensive: the key itself must always be offerable.
        if (!values.some(f => f.path === "key") && entry.key) {
            values.unshift({label: "Key itself", value: entry.key, path: "key"});
        }
        if (!values.length) {
            setStatus("No mappable fields for this entry.", true);
            return;
        }
        setStatus(`Map values from "${entry.key}" to the fields below, then click Apply.`);

        const table = document.createElement("div");
        table.style.cssText = "display: flex; flex-direction: column; gap: 6px; border-top: 1px solid #444; padding-top: 10px;";
        targets.forEach(def => {
            const wrap = document.createElement("div");
            wrap.style.cssText = "display: grid; grid-template-columns: 140px minmax(0,1fr) minmax(0,1fr); gap: 6px; align-items: center; font-size: 11px;";
            const lab = document.createElement("label");
            lab.textContent = def.label;
            lab.style.cssText = "color: #82b1ff;";
            const select = document.createElement("select");
            select.style.cssText = "width: 100%; padding: 4px; background: #333; color: #fff; border: 1px solid #555; border-radius: 3px; font-size: 11px;";
            const blank = document.createElement("option");
            blank.value = "";
            blank.textContent = "— leave unchanged —";
            select.appendChild(blank);
            values.forEach((f, idx) => {
                const opt = document.createElement("option");
                opt.value = String(idx);
                opt.textContent = `${f.label}: ${f.value}`;
                if (f.path) opt.title = f.path;
                select.appendChild(opt);
            });
            const input = document.createElement("input");
            input.type = "text";
            input.placeholder = "Value (editable)";
            input.style.cssText = "width: 100%; box-sizing: border-box; padding: 4px; background: #333; color: #fff; border: 1px solid #555; border-radius: 3px; font-size: 11px;";
            const currentInput = targetInput(def);
            const current = currentInput ? currentInput.value : "";
            if (current) input.title = `Current value: ${current}`;
            select.onchange = () => {
                if (select.value === "") {
                    input.value = "";
                    return;
                }
                const picked = values[Number(select.value)];
                input.value = picked ? picked.value : "";
            };
            wrap.append(lab, select, input);
            table.appendChild(wrap);
            mappingRows.push({def, select, input});
        });
        mappingDiv.appendChild(table);
        applyBtn.disabled = false;
    }

    async function doSearch() {
        const q = queryInput.value.trim();
        if (!q) {
            setStatus("Enter a title, artist, or other text to search songs.json.", true);
            return;
        }
        searchBtn.disabled = true;
        resultsDiv.textContent = "";
        mappingDiv.textContent = "";
        mappingRows = [];
        applyBtn.disabled = true;
        setStatus("Searching songs.json…");
        try {
            const params = new URLSearchParams();
            params.append('q', q);
            params.append('limit', limitSelect.value);
            const resp = await songFetch(`${serverBase}/songs_search?${params.toString()}`);
            const data = await resp.json();
            if (!data.ok) {
                setStatus(data.error || "Search failed", true);
                return;
            }
            const results = data.results || [];
            if (!results.length) {
                setStatus("No songs.json entries matched. Try another search.", true);
                return;
            }
            setStatus(`${results.length} entr${results.length === 1 ? "y" : "ies"} found — select one to choose fields.`);
            results.forEach(entry => resultsDiv.appendChild(createResultRow(entry)));
        } catch (e) {
            console.error("JRPD: songs.json search failed", e);
            setStatus("Search failed: " + (e && e.message ? e.message : e), true);
        } finally {
            searchBtn.disabled = false;
        }
    }

    searchBtn.onclick = doSearch;
    queryInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
            e.preventDefault();
            doSearch();
        }
    });

    overlay.appendChild(modal);
    (typeof jrpdOverlayParent === "function" ? jrpdOverlayParent() : document.body).appendChild(overlay);
}