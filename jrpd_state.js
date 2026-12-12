// JRPD State Variables
// Shared state across all JRPD modules

// Central server host config (Fix 4: single source of truth).
// Override via localStorage 'jrpd-server-host' if your LAN IP changes.
var JRPD_LOCAL_HOST = 'http://127.0.0.1:5000';
var JRPD_BILIBILI_HOST = 'http://192.168.100.108:5000';

function jrpdGetServerBase() {
    try {
        const override = localStorage.getItem('jrpd-server-host');
        if (override) return override;
    } catch (e) {}
    const hostname = window.location.hostname;
    return hostname.includes('bilibili.com') ? JRPD_BILIBILI_HOST : JRPD_LOCAL_HOST;
}

let marks = [];
let vid = "";
let lastMarkTime = 0;
let lastEndTime = 0;
let lastRecordedTs = -1;
let lastStatusMsg = "";
let currentGapStart = -1;
let currentGapEnd = -1;
let isReviewMode = false;
let jrpdIsBilibiliSession = false; // current session is a Bilibili video (from /status)
let reviewLastMtime = 0;
let reviewLoopActive = false;
let reviewActiveGapTs = null;
let reviewSelectedTs = null;
let panelAutoOpened = false; // auto-opened the results panel for current video (once per video)
let songListsCache = null;
let songListsLoading = false;
let songListsFetchedAt = 0; // ms timestamp of last successful /song_lists fetch
let songListsRenderedJson = null; // JSON of the data currently rendered in the panel

// Previous results snapshot for identification detection (ts -> song text; null = not initialized yet)
let jrpdPrevResultsMap = null;

// Session-only engine provenance from /results_file (ts -> engine key), used
// by native row tooltips to say which engine supplied the displayed song.
let jrpdRowSources = {};

// Gap ends from /results_file (start ts -> end ts), recorded by END during
// live marking. Sparse: rows without an END simply have no entry.
let jrpdRowEnds = {};

// Latest identification highlight (ts of most recent success/fail + outcome)
let jrpdLatestIdentTs = null;
let jrpdLatestIdentOk = false;
// Set when a new identification needs a scroll-into-view after (re)render
let jrpdLatestIdentNeedsScroll = false;

// Flagged timestamps for manual review (persisted in localStorage, session-to-session)
let flaggedTimestamps = new Set();