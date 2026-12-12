"""
HTTP server for JRPD marker system.
Handles communication between browser userscript and Python backend.

Uses aiohttp for async I/O, eliminating thread overhead and improving concurrency.
"""
import asyncio
import json
import os
import logging
import subprocess
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Optional, Dict, Any, List

from aiohttp import web

import bili_results
import musicbrainz_lookup
from config import PORT, SONG_OVERRIDES_FILE, EDITOR_PATH, RUNS_DIR, runtime
from config import ENGINE_ORDER as DEFAULT_ENGINE_ORDER, normalize_engine_order
from audio_utils import (
    format_display_name,
    format_timestamp_for_youtube,
    is_bilibili_video_id,
)
from song_db import (
    SONG_OVERRIDES, save_song_overrides, load_song_overrides, _atomic_write_json,
    entry_display_title, lookup_song_variant, search_songs,
)

# Note: load_song_overrides() is called by the main script, not here

logger = logging.getLogger("JRPD")

# Pre-compiled regex patterns for performance
_TIMESTAMP_PATTERN = re.compile(r'^(\d+:\d{2}(?::\d{2})?)\s?(.*)')

def to_results_file_text(value):
    """
    Render a progress.json results value exactly the way save_state() writes
    it to a results.txt line ("Unidentified"/None -> blank line text,
    everything else verbatim). Used to compare persisted rows between the two
    files on resume.
    """
    if value is None or value == "Unidentified":
        return ""
    return value


def update_results_line(filepath: Path, ts: str, new_content: str) -> bool:
    """
    Update a specific timestamp line in the results file.
    If the timestamp does not exist yet, inserts it in sorted order.
    If the file does not exist, creates it.
    
    Args:
        filepath: Path to the results.txt file
        ts: Timestamp to find and update (e.g., "1:30")
        new_content: New content to write after the timestamp
        
    Returns:
        True if the line was written, False on OS error
    """
    try:
        import shared_utils
        filepath.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        if filepath.exists():
            with open(filepath, "r", encoding="utf-8") as f:
                lines = f.readlines()

        new_lines = []
        replaced = False
        for line in lines:
            stripped = line.rstrip('\n').rstrip('\r')
            m = _TIMESTAMP_PATTERN.match(stripped)
            if m and m.group(1) == ts and not replaced:
                new_lines.append(f"{ts} {new_content}\n")
                replaced = True
            else:
                new_lines.append(line if line.endswith('\n') else line + '\n')

        if not replaced:
            new_lines.append(f"{ts} {new_content}\n")
            def _get_ts(l):
                m = _TIMESTAMP_PATTERN.match(l.strip())
                return shared_utils.parse_ts(m.group(1)) if m else 0.0
            new_lines.sort(key=_get_ts)

        with _STATE_FILES_LOCK:
            with open(filepath, "w", encoding="utf-8", newline='') as f:
                f.writelines(new_lines)
        return True
    except OSError as e:
        logger.warning(f"Error updating results line in {filepath}: {e}")
        return False


def delete_results_line(filepath: Path, ts: str) -> bool:
    """
    Delete every line for a specific timestamp from the results file
    (the entire row, timestamp included). All other lines — including
    non-timestamp lines — are preserved verbatim. Never creates the file.

    Returns:
        True if at least one line for ts was removed, False if the
        timestamp was not present or on OS error
    """
    try:
        if not filepath.exists():
            return False
        with open(filepath, "r", encoding="utf-8") as f:
            lines = f.readlines()

        new_lines = []
        removed = False
        for line in lines:
            stripped = line.rstrip('\n').rstrip('\r')
            m = _TIMESTAMP_PATTERN.match(stripped)
            if m and m.group(1) == ts:
                removed = True
            else:
                new_lines.append(line if line.endswith('\n') else line + '\n')

        if not removed:
            return False

        with _STATE_FILES_LOCK:
            with open(filepath, "w", encoding="utf-8", newline='') as f:
                f.writelines(new_lines)
        return True
    except OSError as e:
        logger.warning(f"Error deleting results line in {filepath}: {e}")
        return False


class JsonFileCache:
    """
    Simple JSON file cache with modification time checks.
    Avoids redundant disk I/O by caching file contents and only re-reading when modified.
    """
    def __init__(self):
        self._cache: Dict[str, Any] = {}
        self._mtimes: Dict[str, float] = {}

    def get(self, filepath: Path) -> Optional[Dict[str, Any]]:
        """
        Get JSON data from cache or read from file if not cached or modified.
        Returns None if file doesn't exist or can't be parsed.
        """
        try:
            if not filepath.exists():
                return None

            current_mtime = filepath.stat().st_mtime
            cache_key = str(filepath)

            if cache_key in self._cache and self._mtimes.get(cache_key) == current_mtime:
                return self._cache[cache_key]

            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._cache[cache_key] = data
            self._mtimes[cache_key] = current_mtime
            return data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"[CACHE] Error reading {filepath}: {e}")
            return None

    def invalidate(self, filepath: Path):
        """Invalidate cache entry for a file."""
        cache_key = str(filepath)
        self._cache.pop(cache_key, None)
        self._mtimes.pop(cache_key, None)


# Global file cache instance
_file_cache = JsonFileCache()

# Session-only identification cache. Maps a row's timestamp to the per-engine
# answers already obtained this process. Each engine slot is either None
# (never queried yet) or a compact payload shaped like _summarize_identify_source's
# output. Deliberately in-memory only: it lives exactly as long as the Python
# session and is never written to disk.
IDENT_ENGINES = ("shazam", "ncm", "aha", "acrcloud")
_ident_cache: Dict[str, Dict[str, Any]] = {}


class ServerState:
    """
    Container for runtime server state.
    Encapsulates all mutable state for the HTTP server.
    """
    def __init__(self):
        self.main_loop = None
        self.mark_queue = None
        self.results: Dict[str, str] = {}
        self.results_keys: Dict[str, str] = {}  # row ts -> registered song key (exact row ownership)
        # Gap ends recorded by END during live marking: start ts -> end ts.
        # Sparse/optional per row; rows without an entry keep the next-mark
        # segment length. Persisted in progress.json, never in results.txt.
        self.gap_ends: Dict[str, str] = {}
        self.is_finished = False
        self.is_session_done = False
        self.quit_requested = False
        self.results_file_path: Optional[str] = None
        self.review_done_event = None
        self.review_done_kind: Optional[str] = None
        self.audio_path: Optional[str] = None
        self.snippets_dir: Optional[str] = None
        self.flagged_ts = set()
        # Authoritative gap per row, recorded by the auto pass. /identify_all
        # reuses it so the sliding windows (and therefore the cache key) match
        # exactly what the automatic identification used.
        self.row_gaps: Dict[str, float] = {}
        # Video length in seconds, used by the derived bilibili_results.txt
        # to keep the last mark >=10s before the end of the video.
        self.video_duration: float = 0.0
        # One-shot rate-limit warnings raised by the auto pass, drained by
        # /status (polled every second by the userscript). Written from the
        # main asyncio loop, read from the aiohttp server thread.
        self.ident_alerts: List[Dict[str, Any]] = []
        # Single-flight guard: only one identification sweep (auto pass or
        # re-identify job) may hit the engines at a time.
        self.ident_busy: bool = False
        # Session-only provenance: row ts -> engine key that supplied the
        # displayed song. Mirrors the session-only _ident_cache; hand-edited
        # rows have no entry and the UI says "unknown".
        self.row_sources: Dict[str, str] = {}
        # Engine pipeline order (user-reorderable from the panel dialog).
        # Initialized from JRPD_ENGINE_ORDER/config; updated live via
        # /set_engine_order. Deliberately NOT cleared by reset(): the
        # browser pref outlives a single video session.
        self.engine_order: List[str] = list(DEFAULT_ENGINE_ORDER)

    def reset(self):
        """Reset state for a new session."""
        self.results = {}
        self.results_keys = {}
        self.gap_ends = {}
        self.is_finished = False
        self.is_session_done = False
        self.quit_requested = False
        self.flagged_ts = set()
        self.row_gaps = {}
        self.video_duration = 0.0
        self.review_done_kind = None
        self.ident_alerts = []
        self.ident_busy = False
        self.row_sources = {}


# Global state instance
state = ServerState()

# Guards state.ident_alerts: auto-pass writes happen on the main asyncio loop
# while /status drains the queue on the server thread.
_ALERTS_LOCK = threading.Lock()

# Guards the single identification slot (auto pass on the main loop vs.
# re-identify jobs on the server thread). Held only for check/set, never
# across an await.
_IDENT_BUSY_LOCK = threading.Lock()


def try_acquire_ident_slot() -> bool:
    """Claim the one-at-a-time identification slot; False if already busy."""
    with _IDENT_BUSY_LOCK:
        if state.ident_busy:
            return False
        state.ident_busy = True
        return True


def release_ident_slot() -> None:
    """Free the identification slot (always call from a finally block)."""
    with _IDENT_BUSY_LOCK:
        state.ident_busy = False

# Serializes progress.json / results.txt writes that can originate from both
# the aiohttp server thread (review-panel edits) and the main asyncio loop
# (marks, auto-identification saves). Python file writes are not transactional
# and interleaved writes corrupt or lose progress/resume data.
_STATE_FILES_LOCK = threading.Lock()


def refresh_bilibili_results(meta=None) -> dict:
    """Regenerate the derived bilibili_results.txt from current state.

    No-op for YouTube sessions; raw results.txt is never touched.
    """
    if not state.results_file_path or not is_bilibili_video_id(runtime.VIDEO_ID):
        return {"ok": False, "msg": "not a Bilibili session"}
    try:
        return bili_results.write_bilibili_results(
            Path(state.results_file_path), runtime.VIDEO_ID,
            dict(state.results), set(state.flagged_ts),
            state.video_duration, meta=meta, lock=_STATE_FILES_LOCK)
    except Exception as e:
        logger.warning(f"[BILI] Could not write derived results: {e}")
        return {"ok": False, "msg": str(e)}


def save_progress_file():
    """
    Persist progress.json from the current in-memory state (results + keys).

    Commit points: every review-panel edit endpoint calls this right after
    updating state.results / state.results_keys, so quitting at any moment
    (Ctrl+C or the panel Quit button) leaves results.txt and progress.json
    consistent. Previously panel edits only landed in results.txt and
    progress.json stayed behind until the next main-loop save_state() — in
    review mode there is none, so a quit there resumed the pre-edit state and
    results.txt reverted on the next save ("added song reverts to old song").

    Atomic (temp file + os.replace via song_db._atomic_write_json) and
    guarded by _STATE_FILES_LOCK: safe to call from the server thread while
    the main loop's save_state() is running. Returns True on success.
    """
    if not state.results_file_path:
        return False
    progress_path = Path(state.results_file_path).parent / "progress.json"
    try:
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        # Snapshot: the dicts mutate concurrently during identification.
        payload = {"results": dict(state.results), "keys": dict(state.results_keys),
                   "gap_ends": dict(state.gap_ends)}
        with _STATE_FILES_LOCK:
            _atomic_write_json(progress_path, payload)
        return True
    except Exception as e:
        logger.warning(f"[PROGRESS] Could not save {progress_path.name}: {e}")
        return False


def _cors_headers():
    """Return CORS headers for responses."""
    return {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Headers': 'Content-Type',
    }


async def _json_response(data: Dict[str, Any], status: int = 200) -> web.Response:
    """Create a JSON response with proper headers."""
    return web.json_response(
        data,
        status=status,
        headers={
            'Access-Control-Allow-Origin': '*',
            'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
        }
    )


async def _status_response(status: str = "ok", message: Optional[str] = None) -> web.Response:
    """Create a simple status response."""
    response = {"status": status}
    if message:
        response["msg"] = message
    return await _json_response(response)


async def handle_options(request: web.Request) -> web.Response:
    """Handle CORS preflight requests."""
    return web.Response(headers=_cors_headers())


async def handle_add_mark(request: web.Request) -> web.Response:
    """Handle /add_mark endpoint."""
    try:
        ts = request.query.get('ts', '0')
        if state.main_loop and state.mark_queue:
            state.main_loop.call_soon_threadsafe(state.mark_queue.put_nowait, ts)
        return await _status_response("queued")
    except Exception as e:
        logger.error(f"Error in add_mark: {e}")
        return await _status_response("error", str(e))


async def handle_status(request: web.Request) -> web.Response:
    """Handle /status endpoint."""
    try:
        # Determine status message
        status_msg = ""
        if state.is_session_done:
            status_msg = "All identified! Finishing..."
        elif state.is_finished:
            processing_count = sum(1 for v in state.results.values() if v == "Processing...")
            if processing_count > 0:
                status_msg = f"Still identifying {processing_count} songs..."
            else:
                unidentified_count = sum(1 for v in state.results.values() if v == "Unidentified")
                if unidentified_count > 0:
                    status_msg = f"Marking finished — {unidentified_count} unidentified (edit in review panel)"
                else:
                    status_msg = "All identified! Finishing..."

        # One-shot rate-limit warnings from the auto pass: copy + drain so
        # every queued event is toasted exactly once by the userscript.
        with _ALERTS_LOCK:
            alerts = list(state.ident_alerts)
            state.ident_alerts.clear()
        response = {
            "status_msg": status_msg,
            "is_review_mode": state.is_session_done,
            "is_bilibili": is_bilibili_video_id(runtime.VIDEO_ID),
            "ident_alerts": alerts,
            "engine_order": list(state.engine_order),
        }
        return await _json_response(response)
    except Exception as e:
        logger.error(f"Error in status: {e}")
        return await _status_response("error", str(e))


async def handle_results_file(request: web.Request) -> web.Response:
    """Handle /results_file endpoint."""
    # Snapshot the session-only engine provenance alongside the text lines so
    # the panel can label each row on hover without extra requests.
    result = {"lines": [], "mtime": 0, "sources": dict(state.row_sources),
              "ends": dict(state.gap_ends)}
    try:
        if state.results_file_path and Path(state.results_file_path).exists():
            result["mtime"] = os.path.getmtime(state.results_file_path)
            with open(state.results_file_path, "r", encoding="utf-8") as f:
                result["lines"] = [line.rstrip('\n').rstrip('\r') for line in f.readlines()]
            logger.debug(f"[RESULTS_FILE] Read {len(result['lines'])} lines from {state.results_file_path}")
        elif state.results:
            # Fallback to in-memory state.results when results.txt has not been flushed yet
            import shared_utils
            result["lines"] = [
                f"{m} {state.results[m] if state.results[m] not in ('Unidentified', 'Processing...') else (state.results[m] if state.results[m] == 'Processing...' else '')}".rstrip()
                for m in sorted(state.results.keys(), key=shared_utils.parse_ts)
            ]
            result["mtime"] = 1.0
            logger.debug(f"[RESULTS_FILE] Generated {len(result['lines'])} lines from in-memory results")
        else:
            logger.debug(f"[RESULTS_FILE] No results available yet")
    except OSError as e:
        logger.warning(f"[RESULTS_FILE] Error reading: {e}")
    except Exception as e:
        logger.warning(f"[RESULTS_FILE] Unexpected error: {e}")

    return await _json_response(result)


async def handle_append_bili_meta(request: web.Request) -> web.Response:
    """Regenerate the derived bilibili_results.txt from the panel."""
    if not state.results_file_path:
        return await _json_response(
            {"status": "error", "ok": False,
             "msg": "no active results file"})
    try:
        result = await asyncio.to_thread(refresh_bilibili_results)
        if result["ok"]:
            logger.info(f"[BILI] Derived results regenerated via panel: {result['path']}")
        return await _json_response({"status": "ok" if result["ok"] else "error",
                                     **result})
    except Exception as e:
        logger.warning(f"[BILI] Panel derived-results request failed: {e}")
        return await _json_response(
            {"status": "error", "ok": False, "msg": str(e)})


async def handle_open_editor(request: web.Request) -> web.Response:
    """Open results.txt in the editor (plus the derived file on Bilibili)."""
    if not state.results_file_path:
        logger.warning("[OPEN] No results file path available")
        return await _status_response()

    try:
        results_path = Path(state.results_file_path)
        paths = []
        if results_path.exists():
            paths.append(results_path)
        else:
            logger.warning("[OPEN] results.txt does not exist yet")
        if is_bilibili_video_id(runtime.VIDEO_ID):
            bili_path = results_path.parent / bili_results.BILI_RESULTS_NAME
            if bili_path.exists():
                paths.append(bili_path)
            else:
                logger.warning("[OPEN] bilibili_results.txt does not exist yet")

        if not paths:
            return await _status_response()

        editor_exists = os.path.exists(EDITOR_PATH)
        # Notepad++ is single-instance: two quick, separate launches race for
        # ownership and can open the derived tab before results.txt. Passing
        # all paths to one invocation keeps the tab order deterministic
        # (results.txt first, bilibili_results.txt next). Plain notepad.exe
        # ignores extra arguments, so it still gets one launch per file.
        combine_paths = not editor_exists or "notepad++" in Path(EDITOR_PATH).name.lower()

        def launch(target_paths):
            names = ", ".join(p.name for p in target_paths)
            if editor_exists:
                subprocess.Popen([EDITOR_PATH, *(str(p) for p in target_paths)])
                logger.info(f"[OPEN] {names} opened in editor: {EDITOR_PATH}")
            else:
                quoted = " ".join(f'"{p}"' for p in target_paths)
                subprocess.Popen(f'start notepad++ {quoted}', shell=True)
                logger.info(f"[OPEN] {names} opened via notepad++ command")

        try:
            if combine_paths:
                launch(paths)
            else:
                for path in paths:
                    try:
                        launch([path])
                    except OSError as e:
                        logger.warning(f"[OPEN] Could not open {path.name} in editor: {e}")
                    except Exception as e:
                        logger.warning(f"[OPEN] Unexpected error opening {path.name}: {e}")
        except OSError as e:
            logger.warning(f"[OPEN] Could not open editor: {e}")
        except Exception as e:
            logger.warning(f"[OPEN] Unexpected error opening editor: {e}")
    except Exception as e:
        logger.warning(f"[OPEN] Unexpected error: {e}")

    return await _status_response()


async def handle_review_done(request: web.Request) -> web.Response:
    """Handle /review_done endpoint - ends the review loop."""
    state.review_done_kind = "done"
    if state.main_loop and state.review_done_event:
        state.main_loop.call_soon_threadsafe(state.review_done_event.set)
    return await _status_response()


async def handle_close_review(request: web.Request) -> web.Response:
    """Handle /close_review endpoint."""
    state.review_done_kind = "close"
    if state.main_loop and state.review_done_event:
        state.main_loop.call_soon_threadsafe(state.review_done_event.set)
    return await _status_response()


def _arm_quit_watchdog(delay: float = 4.0) -> None:
    """Arm a one-shot force-quit timer in the server's own event loop.

    The main loop in label_marks_complete normally observes quit_requested /
    review_done_event and exits by itself (the console prints the [QUIT]
    lines and the process ends, like pressing Ctrl+C). If the main thread is
    stuck in a blocking phase (e.g. a long synchronous audio download before
    the loop starts), it cannot react yet — the watchdog force-terminates the
    whole process after the grace period so the console always quits.
    """
    def _force_exit():
        logger.warning("[QUIT] Graceful quit timed out; force-terminating process.")
        os._exit(0)

    try:
        asyncio.get_running_loop().call_later(delay, _force_exit)
    except RuntimeError as e:
        logger.warning(f"[QUIT] Could not arm force-quit watchdog: {e}")


async def handle_quit_session(request: web.Request) -> web.Response:
    """Handle /quit_session endpoint — abort the session, delete local audio.

    Removes the session's audio file, partial download leftovers and snippet
    temp files. Text/JSON outputs (results.txt, progress.json) are untouched.

    Wakes the main loop so label_marks_complete.py exits: mid-identification
    via the quit_requested flag, review mode via review_done_event (kind
    "quit").
    """
    _delete_session_audio()
    state.quit_requested = True
    if state.main_loop and state.review_done_event:
        state.review_done_kind = "quit"
        state.main_loop.call_soon_threadsafe(state.review_done_event.set)
    # Belt-and-braces: if the graceful path above can't finish because the
    # main thread is blocked (e.g. mid-download), force-quit the process.
    _arm_quit_watchdog()
    return await _status_response()


async def handle_song_lists(request: web.Request) -> web.Response:
    """Handle /song_lists endpoint."""
    result = {"songs": []}
    try:
        # Use cached file reads to avoid redundant I/O
        songs_data = _file_cache.get(SONG_OVERRIDES_FILE)
        if songs_data:
            for key in sorted(songs_data.keys(), key=lambda x: x.lower()):
                data = songs_data[key]
                # Skip discarded songs
                if data.get('discard'):
                    continue
                display = format_display_name(entry_display_title(key, data), data.get('intl'), data.get('artist_orig'), data.get('artist_intl'))
                result["songs"].append({
                    "display": display,
                    "key": key,
                    "intl": data.get('intl', ''),
                    "artist_orig": data.get('artist_orig', ''),
                    "artist_intl": data.get('artist_intl', '')
                })
    except Exception as e:
        logger.warning(f"[SONG_LISTS] Unexpected error: {e}")

    return await _json_response(result)


async def handle_update_result(request: web.Request) -> web.Response:
    """Handle /update_result endpoint."""
    ts = request.query.get('ts')
    song = request.query.get('song')
    old_song = request.query.get('old_song')
    source = request.query.get('source')

    result = {"status": "ok", "replaced": False, "actions": []}

    if not ts or song is None or not state.results_file_path:
        result["status"] = "error"
        result["msg"] = "missing params"
        return await _json_response(result)

    try:
        logger.info(f"[UPDATE_RESULT] Looking for timestamp: '{ts}'")
        canonical, _ = _split_flag_marker(song)
        replaced = update_results_line(Path(state.results_file_path), ts, canonical)

        result["replaced"] = replaced
        if replaced:
            result["actions"].append("updated_results")
        # In-memory is the source for the next results.txt rewrite; the edit is
        # committed to progress.json immediately below, so a quit right after
        # this request resumes this exact state (no "old song" revert).
        state.results[ts] = canonical
        if canonical:
            _note_row_key(ts, display=canonical)
        else:
            # Blanked row: drop ownership binding
            state.results_keys.pop(ts, None)
        # Provenance for the hover tooltip: an explicit engine pick from the
        # re-identify modal is recorded; any other edit clears it so the row
        # never claims an engine that didn't supply the current text.
        if canonical and source in IDENT_ENGINES:
            state.row_sources[ts] = source
        else:
            state.row_sources.pop(ts, None)
        # Assigning (or blanking) a song is an explicit fix: clear any manual-review flag
        state.flagged_ts.discard(ts)
        save_progress_file()
        refresh_bilibili_results()
        logger.info(f"[UPDATE_RESULT] {ts} -> {canonical}")

    except OSError as e:
        logger.warning(f"[UPDATE_RESULT] File error: {e}")
        result["status"] = "error"
        result["msg"] = str(e)
    except Exception as e:
        logger.warning(f"[UPDATE_RESULT] Unexpected error: {e}")
        result["status"] = "error"
        result["msg"] = str(e)

    return await _json_response(result)


async def handle_delete_result(request: web.Request) -> web.Response:
    """Handle /delete_result endpoint — remove an entire row, timestamp included."""
    ts = request.query.get('ts')

    result = {"status": "ok", "deleted": False, "actions": []}

    if not ts or not state.results_file_path:
        result["status"] = "error"
        result["msg"] = "missing params"
        return await _json_response(result)

    try:
        logger.info(f"[DELETE_RESULT] Deleting timestamp: '{ts}'")
        removed_from_file = delete_results_line(Path(state.results_file_path), ts)
        # The row may exist only in memory (results.txt not flushed yet);
        # either source counts as deleted.
        in_state = ts in state.results
        deleted = removed_from_file or in_state

        # Purge every per-row record so no later save can resurrect the row.
        state.results.pop(ts, None)
        state.results_keys.pop(ts, None)
        state.row_sources.pop(ts, None)
        state.row_gaps.pop(ts, None)
        state.flagged_ts.discard(ts)
        _ident_cache.pop(ts, None)
        state.gap_ends.pop(ts, None)
        # A previous row's recorded gap end may point at this ts; drop the
        # dangling pointer so it falls back to next-mark segment length.
        for start_ts in [k for k, v in state.gap_ends.items() if v == ts]:
            state.gap_ends.pop(start_ts, None)

        result["deleted"] = deleted
        if deleted:
            result["actions"].append("deleted_row")
        # Commit points (same as /update_result): progress.json so a quit /
        # resume cannot resurrect the row, derived file without the row.
        save_progress_file()
        refresh_bilibili_results()
        logger.info(f"[DELETE_RESULT] {ts} deleted={deleted}")

    except OSError as e:
        logger.warning(f"[DELETE_RESULT] File error: {e}")
        result["status"] = "error"
        result["msg"] = str(e)
    except Exception as e:
        logger.warning(f"[DELETE_RESULT] Unexpected error: {e}")
        result["status"] = "error"
        result["msg"] = str(e)

    return await _json_response(result)


async def handle_get_song_data(request: web.Request) -> web.Response:
    """Handle /get_song_data endpoint."""
    key = request.query.get('key')

    if not key:
        return await _json_response({"error": "missing key"}, status=400)

    if key in SONG_OVERRIDES:
        result = SONG_OVERRIDES[key].copy()
    else:
        # Return empty dict for missing keys
        result = {}

    return await _json_response(result)


async def handle_musicbrainz_search(request: web.Request) -> web.Response:
    """GET /musicbrainz_search — find candidate recordings for a song title.

    The library call is blocking, so it runs in a worker thread to keep the
    aiohttp event loop (and the userscript's other endpoints) responsive.
    """
    query = (request.query.get('q') or '').strip()
    artist = (request.query.get('artist') or '').strip()
    try:
        limit = int(request.query.get('limit') or 0)
    except (TypeError, ValueError):
        limit = 0
    try:
        result = await asyncio.to_thread(
            musicbrainz_lookup.search, query, artist, limit or None
        )
        return await _json_response({"ok": True, **result})
    except musicbrainz_lookup.MusicBrainzLookupError as e:
        return await _json_response({"ok": False, "error": str(e)})
    except Exception as e:
        logger.warning(f"[MBZ] Search request failed: {e}")
        return await _json_response({"ok": False, "error": str(e)})


async def handle_musicbrainz_detail(request: web.Request) -> web.Response:
    """GET /musicbrainz_detail — flatten one recording into mappable fields."""
    mbid = (request.query.get('id') or '').strip()
    try:
        result = await asyncio.to_thread(musicbrainz_lookup.get_fields, mbid)
        return await _json_response({"ok": True, **result})
    except musicbrainz_lookup.MusicBrainzLookupError as e:
        return await _json_response({"ok": False, "error": str(e)})
    except Exception as e:
        logger.warning(f"[MBZ] Detail request failed: {e}")
        return await _json_response({"ok": False, "error": str(e)})


async def handle_songs_search(request: web.Request) -> web.Response:
    """GET /songs_search — search songs.json entries for the edit-panel lookup.

    Each result carries its key plus flattened {label, value, path} fields
    (key itself first) that the dialog maps onto the edit form's text boxes.
    In-memory substring scan, so no worker thread is needed.
    """
    query = (request.query.get('q') or request.query.get('query') or '').strip()
    try:
        limit = int(request.query.get('limit') or 0)
    except (TypeError, ValueError):
        limit = 0
    try:
        result = search_songs(query, limit or None)
        return await _json_response({"ok": True, **result})
    except Exception as e:
        logger.warning(f"[SONGS_SEARCH] Search request failed: {e}")
        return await _json_response({"ok": False, "error": str(e)})


# Rows written before the raw-output change had "(CV...)" stripped from the
# artist. Keep a CV-strip-only normalizer so those legacy rows still reverse-map
# to their key. New rows are written verbatim and match without this shim.
_LEGACY_CV_IN_PARENS_PATTERN = re.compile(
    r'\s*\((?:[^()]|\([^()]*\))*[Cc][Vv](?:[^()]|\([^()]*\))*\)'
)
_LEGACY_MULTI_SPACE_PATTERN = re.compile(r' +')


def _legacy_display_for_match(display):
    """Normalize a display string the way legacy rows were written.

    Mirrors the old artist CV cleanup plus the old space collapsing, used only
    for reverse-matching existing results.txt rows. Output text is never
    normalized — new rows are written verbatim.
    """
    if not display:
        return display
    parts = display.split(' - ')
    if len(parts) < 2:
        return display
    title = ' - '.join(parts[:-1])
    artist = _LEGACY_CV_IN_PARENS_PATTERN.sub('', parts[-1])
    return _LEGACY_MULTI_SPACE_PATTERN.sub(' ', f"{title} - {artist}")


def _row_artist_part(display):
    """Artist segment of a results row (text after the template's last ' - ')."""
    parts = (display or '').rsplit(' - ', 1)
    return parts[1].strip() if len(parts) == 2 else ''


def _artist_match_key(value):
    """Normalize an artist string for row matching (legacy CV strip + spaces)."""
    value = _LEGACY_CV_IN_PARENS_PATTERN.sub('', value or '')
    return _LEGACY_MULTI_SPACE_PATTERN.sub(' ', value).strip()


def _entry_artist_matches_row(data, display):
    """Does the entry's artist agree with the artist slot of a row?

    Unbound rows are matched to entries by title text; without this check a
    second recording of the same title would be claimed by (and rewritten to)
    the entry reserved for another artist. Entries without an artist, or rows
    without an artist slot, impose no restriction.
    """
    data = data or {}
    ori = (data.get('artist_orig') or '').strip()
    intl = (data.get('artist_intl') or '').strip()
    candidates = {ori, intl}
    if ori and intl:
        # The rendered form when both are stored: "orig (intl)".
        candidates.add(f"{ori} ({intl})")
    candidates.discard('')
    if not candidates:
        return True
    row_artist = _row_artist_part(display)
    if not row_artist:
        return True
    row_key = _artist_match_key(row_artist)
    return any(row_key == _artist_match_key(candidate) for candidate in candidates)


def _exact_display_to_key(display):
    """Exact reverse match: rebuild each known key's display and compare.

    Returns the owning key or None. (Keys are raw engine titles now, so a row
    display like "A (something) (EN name) - artist" can't be parsed from text;
    the display format belongs to the server.) Both sides go through the
    legacy CV-strip shim so old stripped rows still map to the right key.
    """
    display_key = _legacy_display_for_match(display)
    stores = (SONG_OVERRIDES,)
    for store in stores:
        for key, data in store.items():
            try:
                candidate = format_display_name(
                    entry_display_title(key, data),
                    data.get('intl'),
                    data.get('artist_orig'),
                    data.get('artist_intl'),
                    data.get('info')
                )
            except Exception:
                continue
            if _legacy_display_for_match(candidate) == display_key:
                return key
    return None


def _note_row_key(ts, key=None, display=None):
    """Record which registered song key a results row belongs to.

    The binding is persisted in progress.json (results_keys) and drives exact
    row identification for the edit modal and row rewrites. When only display
    text is available, an exact format match resolves the key; otherwise an
    existing binding is kept (raw text edits rarely change the underlying song).
    """
    if not ts:
        return
    if key:
        state.results_keys[ts] = key
        return
    if not display:
        return
    matched = _exact_display_to_key(display)
    if matched:
        state.results_keys[ts] = matched
    # No exact match: keep the existing binding (if any) untouched.


async def handle_song_key_from_display(request: web.Request) -> web.Response:
    """Handle /song_key_from_display endpoint.

    Reverse-match a results-row display string back to its registration key.

    1) Row key binding (exact): if progress.json recorded the row's key, it wins.
    2) Exact match: rebuild each known key's display and compare.
    3) Heuristic fallback: song part before " - ", but only if it is a real
       registered key whose artist agrees with the row, or this artist's
       variant of that title. Never fabricate a key from display text.
    """
    ts = (request.query.get('ts') or '').strip()
    bound = state.results_keys.get(ts) if ts else None
    if bound:
        return web.json_response({"key": bound, "exact": True}, headers=_cors_headers())

    display = (request.query.get('display') or '').strip()

    if not display:
        return web.json_response({"key": bound or None, "exact": False}, headers=_cors_headers())

    key = _exact_display_to_key(display)
    if key:
        return web.json_response({"key": key, "exact": True}, headers=_cors_headers())

    # Heuristic fallback: song part before " - ". A candidate must agree with
    # the row's artist: the same title can be reserved by a see_artist entry
    # for a different recording, and linking the row to it would show (and
    # rewrite) the wrong song. Fall back to this artist's variant of the title.
    song_part = display.split(' - ')[0].strip()
    if song_part:
        entry = SONG_OVERRIDES.get(song_part)
        if entry is not None and _entry_artist_matches_row(entry, display):
            return web.json_response({"key": song_part, "exact": False}, headers=_cors_headers())
        variant_key, variant_data = lookup_song_variant(song_part, _row_artist_part(display))
        if variant_data is not None:
            return web.json_response({"key": variant_key, "exact": False}, headers=_cors_headers())

    # No linked entry: report no key instead of inventing one from the display
    # text (which would open an empty edit modal and allow a doomed rename).
    return web.json_response({"key": None, "exact": False}, headers=_cors_headers())


def _row_matches_song_part(song_part, key, known_keys):
    """Decide whether a results row's song text belongs to `key`.

    Match rule: `song_part` must START WITH `key` (key followed by a space,
    "(", or the exact end), AND no other longer known key may also prefix it.
    Longest-match keeps sibling raw variants separate: the row
    "A (Movie Ver.) - other" belongs to key "A (Movie Ver.)", never to "A".
    Plain substring search is unsafe with short raw keys (key "A" would match
    unrelated rows via letters inside e.g. "Artist"/"Another Song").
    """
    def _pref(k):
        return song_part == k or song_part.startswith(k + " ") or song_part.startswith(k + "(")

    if not song_part or not _pref(key):
        return False
    return not any(len(k) > len(key) and _pref(k) for k in known_keys)


async def handle_update_song_vars(request: web.Request) -> web.Response:
    """Handle /update_song_vars endpoint."""
    try:
        # Parse POST data for updating song variables
        post_data = await request.post()

        song_key = post_data.get('key')
        new_song_key = (post_data.get('new_key') or '').strip()
        renaming = bool(new_song_key and new_song_key != song_key)
        edit_ts = (post_data.get('ts') or '').strip()  # the row the user clicked (optional exact anchor)

        # DEBUG: Log incoming parameters
        logger.info(f"[UPDATE_SONG_VARS] DEBUG: Received request")
        logger.info(f"[UPDATE_SONG_VARS] DEBUG: song_key='{song_key}' new_key='{new_song_key}' renaming={renaming}")
        for _f in ('intl', 'artist_orig', 'artist_intl', 'info', 'remap', 'discard', 'see_artist', 'intl_override'):
            logger.info(f"[UPDATE_SONG_VARS] DEBUG: {_f}='{post_data.get(_f, '')}'")
        logger.info(f"[UPDATE_SONG_VARS] DEBUG: SONG_OVERRIDES keys count={len(SONG_OVERRIDES)}")
        logger.info(f"[UPDATE_SONG_VARS] DEBUG: song_key in SONG_OVERRIDES: {song_key in SONG_OVERRIDES}")

        result = {"status": "ok", "actions": []}

        # Snapshot of the entry being edited, taken before a rename turns it
        # into a redirect shell: row-ownership checks still need its artist.
        source_entry_before = dict(SONG_OVERRIDES.get(song_key) or {})

        if not song_key:
            result = {"status": "error", "msg": "song key is required"}
            return await _json_response(result)

        def _is_truthy(v) -> bool:
            return str(v or '').strip().lower() in ('1', 'true', 'on', 'yes', 'checked')

        # Update the song in SONG_OVERRIDES - only store non-empty fields.
        # Empty inputs mean "no value": remove the key instead of persisting ""
        # so untouched fields never override/pollute the entry. Fields absent
        # from the POST are left untouched (partial-update safe).
        text_fields = ('intl', 'artist_orig', 'artist_intl', 'info', 'remap')
        bool_fields = ('discard', 'see_artist', 'intl_override')
        vals = {}
        for field in text_fields:
            if field in post_data:
                vals[field] = (post_data.get(field) or '').strip()
        bool_vals = {}
        for field in bool_fields:
            if field in post_data:
                bool_vals[field] = _is_truthy(post_data.get(field))
        if renaming:
            # Rename semantics: the old key becomes a pure redirect
            # ({remap: new_key}); its stored fields move to the new key
            # (fill-empty-only when the target already exists).
            old_entry = SONG_OVERRIDES.get(song_key)
            if old_entry is None:
                result = {"status": "error", "msg": f"key '{song_key}' not found in songs.json"}
                return await _json_response(result)

            target_entry = SONG_OVERRIDES.setdefault(new_song_key, {})
            moved_any = False
            # Diff the posted form values against the OLD entry to detect what
            # the user actually did in the form (both modals always POST every
            # field, prefilled from the old entry):
            #   unchanged (or absent) -> fill-empty move (never clobbers a
            #                            pre-existing value on the target)
            #   cleared               -> deliberate delete: nothing carries over
            #                            (the target's own value stays untouched)
            #   edited to a new value -> apply the edit on the target
            for field in text_fields:
                # 'remap' is never moved: it becomes the marker of the old shell
                if field == 'remap':
                    continue
                old_val = old_entry.get(field, '')
                form_val = vals.get(field)  # None when absent from the POST
                if form_val is None or form_val == old_val:
                    # untouched -> fill-empty move
                    if old_val and not target_entry.get(field):
                        target_entry[field] = old_val
                        moved_any = True
                elif not form_val:
                    # explicitly cleared: the old value must not carry over
                    pass
                else:
                    # explicitly edited: the new value wins
                    target_entry[field] = form_val
                    moved_any = True
            for field in bool_fields:
                old_on = bool(old_entry.get(field))
                form_on = bool_vals.get(field)  # None when absent from the POST
                if form_on is None or form_on == old_on:
                    # untouched -> fill-empty move
                    if old_on and not target_entry.get(field):
                        target_entry[field] = True
                        moved_any = True
                elif not form_on:
                    # explicitly unchecked: the flag must not carry over
                    pass
                else:
                    # explicitly checked: apply on the target
                    target_entry[field] = True
                    moved_any = True

            # `title` is not a form field but must move with the record, or a
            # renamed variant would start displaying its unique key.
            if old_entry.get('title') and not target_entry.get('title'):
                target_entry['title'] = old_entry['title']
                moved_any = True

            # A target that was a pure redirect shell but just received real
            # fields becomes its own record: clear its remap.
            if moved_any and 'remap' in target_entry:
                target_entry.pop('remap')
                result["actions"].append(f"cleared_target_remap: {new_song_key}")

            # A rename moves fields to the new key while honoring explicit
            # form edits: cleared fields are deleted (not carried over),
            # edited values are applied, and untouched fields move
            # fill-empty-only so a pre-existing target value is never
            # clobbered. The old key keeps only the redirect.
            logger.info("[UPDATE_SONG_VARS] Rename: form edits honored via diff (clear=delete, edit=apply, untouched=fill-empty move)")

            # Old key keeps only the redirect rule.
            old_entry.clear()
            old_entry['remap'] = new_song_key

            # Re-label row key bindings: rows owned by the old raw key now
            # belong to the canonical new key (no results.txt text changes).
            relabeled = 0
            for row_ts, bound in list(state.results_keys.items()):
                if bound == song_key:
                    state.results_keys[row_ts] = new_song_key
                    relabeled += 1
            if relabeled:
                logger.info(f"[UPDATE_SONG_VARS] Re-labeled {relabeled} row key binding(s): {song_key} -> {new_song_key}")

            save_song_overrides()
            result["actions"].append(f"renamed: {song_key} -> {new_song_key}")
            logger.info(f"[UPDATE_SONG_VARS] Renamed '{song_key}' -> '{new_song_key}' (fields moved; old key now remaps)")
        else:
            entry = SONG_OVERRIDES.get(song_key)
            if entry is None:
                # Don't create a new entry when all inputs are empty —
                # untouched fields must not materialize as "" or {}.
                if not any(vals.values()) and not any(bool_vals.values()):
                    logger.info(f"[UPDATE_SONG_VARS] No fields to store for new key: {song_key} (skipped)")
                else:
                    entry = SONG_OVERRIDES.setdefault(song_key, {})
                    for field, val in vals.items():
                        if val:
                            entry[field] = val
                    for field, on in bool_vals.items():
                        if on:
                            entry[field] = True
            else:
                for field, val in vals.items():
                    if val:
                        entry[field] = val
                    elif field == 'intl':
                        # A deliberately cleared intl is an explicit "no intl":
                        # keep the key (empty) so the resolver never re-fills it
                        # from Shazam EN / en_hint. Other empty text fields
                        # still mean "not set" and are removed.
                        entry[field] = ""
                    else:
                        entry.pop(field, None)
                for field, on in bool_vals.items():
                    if on:
                        entry[field] = True
                    else:
                        entry.pop(field, None)

            save_song_overrides()
            result["actions"].append(f"updated_song: {song_key}")
            logger.info(f"[UPDATE_SONG_VARS] Updated song: {song_key}")

        # Rewrite results.txt rows so rows reflect the change.
        # Plain edits: rows owned by song_key are rebuilt from its record.
        # Renames: rows owned by the OLD key are rebuilt from the NEW key's
        #   record (bindings were re-labeled just above).
        # Row ownership, most exact first:
        #   1. progress.json key binding (state.results_keys[ts])
        #   2. the row the user clicked in the review panel (ts anchor, plain
        #      edits only — a rename's anchor row is covered by its binding)
        #   3. legacy text matching for unbound rows (longest-match, see
        #      _row_matches_song_part; keeps sibling raw variants separate)
        # Rows bound to a DIFFERENT key are never rewritten.
        if state.results_file_path and Path(state.results_file_path).exists():
            record_key = new_song_key if renaming else song_key
            song_data = SONG_OVERRIDES.get(record_key, {})
            # On a rename the old key is already a redirect: use the snapshot
            # for unbound-row ownership checks.
            match_data = source_entry_before if renaming else song_data
            new_display = format_display_name(
                entry_display_title(record_key, song_data),
                song_data.get('intl'),
                song_data.get('artist_orig'),
                song_data.get('artist_intl'),
                song_data.get('info')
            )
            known_keys = list(SONG_OVERRIDES.keys())

            # Read and update results.txt
            with open(state.results_file_path, "r", encoding="utf-8") as f:
                lines = f.readlines()

            new_lines = []
            updated_count = 0
            for line in lines:
                stripped = line.rstrip('\n').rstrip('\r')
                m = _TIMESTAMP_PATTERN.match(stripped)
                line_ts = m.group(1) if m else None
                song_part, _ = _split_flag_marker((m.group(2) or "") if m else stripped)
                song_part = song_part.strip()
                bound_key = state.results_keys.get(line_ts) if line_ts else None
                if renaming:
                    # Bindings were re-labeled old -> new, so post-relabel
                    # bindings pointing at the new key are owned rows. Unbound
                    # legacy rows keep the old raw text: match by old name, and
                    # only when their artist agrees with the old entry.
                    matched = bound_key == record_key or (
                        bound_key is None
                        and _row_matches_song_part(song_part, song_key, known_keys)
                        and _entry_artist_matches_row(match_data, song_part)
                    )
                else:
                    if bound_key == song_key:
                        matched = True
                    elif bound_key is None and line_ts and edit_ts and line_ts == edit_ts:
                        # The exact row the user opened the edit modal on. Rows
                        # bound to another entry are never anchored away.
                        matched = True
                    elif bound_key is None:
                        matched = (
                            _row_matches_song_part(song_part, song_key, known_keys)
                            and _entry_artist_matches_row(song_data, song_part)
                        )
                    else:
                        matched = False
                if matched:
                    if m:
                        ts = line_ts
                        # Preserve any manual-review flag on this row
                        _, was_flagged = _split_flag_marker(m.group(2) or "")
                        new_lines.append(f"{ts} {new_display} {FLAG_MARKER}\n" if was_flagged else f"{ts} {new_display}\n")
                        if was_flagged:
                            state.flagged_ts.add(ts)
                        updated_count += 1
                        # Bind ownership + mirror into in-memory results so
                        # save_state() preserves both
                        state.results_keys[ts] = record_key
                        state.results[ts] = new_display
                        logger.info(f"[UPDATE_SONG_VARS] Updated results.txt: {ts} -> {new_display}")
                    else:
                        new_lines.append(f"{new_display}\n")
                        updated_count += 1
                else:
                    new_lines.append(line if line.endswith('\n') else line + '\n')

            if updated_count > 0:
                with _STATE_FILES_LOCK:
                    with open(state.results_file_path, "w", encoding="utf-8", newline='') as f:
                        f.writelines(new_lines)
                result["actions"].append(f"updated_results:{updated_count}")
                logger.info(f"[UPDATE_SONG_VARS] Updated {updated_count} lines in results.txt")

            # Persist the rewritten results and the (re-labeled) row-key
            # bindings right away — renames relabel them in memory only, and a
            # quit here must not resume the pre-edit bindings/text.
            save_progress_file()

        # DEBUG: Log after update
        logger.info(f"[UPDATE_SONG_VARS] DEBUG: After update - SONG_OVERRIDES['{song_key}'] = {SONG_OVERRIDES.get(song_key, 'NOT FOUND')}")
        logger.info(f"[UPDATE_SONG_VARS] DEBUG: SONG_OVERRIDES_FILE = {SONG_OVERRIDES_FILE}")

        return await _json_response(result)

    except Exception as e:
        logger.warning(f"[UPDATE_SONG_VARS] Unexpected error: {e}")
        result = {"status": "error", "msg": str(e)}
        return await _json_response(result)


# Trailing marker for rows flagged for manual review in results.txt
FLAG_MARKER = "🚩"
_FLAG_RE = re.compile(r'\s*🚩\s*$')


def _split_flag_marker(content: str):
    """
    Split a trailing 🚩 flag marker from result line content.

    Returns:
        Tuple of (canonical_content, was_flagged)
    """
    if not content:
        return "", False
    stripped = content.strip()
    canonical = _FLAG_RE.sub('', stripped)
    if canonical != stripped:
        return canonical.strip(), True
    return stripped, False


def rebuild_flags_from_file() -> int:
    """
    Rebuild state.flagged_ts by scanning results.txt for trailing 🚩 markers.
    Also strips any markers that leaked into in-memory results values.

    Returns:
        Number of flagged timestamps
    """
    state.flagged_ts.clear()
    for k in list(state.results.keys()):
        v = state.results[k]
        if isinstance(v, str):
            canonical, was_flagged = _split_flag_marker(v)
            if was_flagged:
                state.results[k] = canonical
                state.flagged_ts.add(k)
    try:
        if state.results_file_path:
            p = Path(state.results_file_path)
            if p.exists():
                with open(p, "r", encoding="utf-8") as f:
                    for raw in f.read().splitlines():
                        m = _TIMESTAMP_PATTERN.match(raw.strip())
                        if m:
                            _, was_flagged = _split_flag_marker(m.group(2) or "")
                            if was_flagged:
                                state.flagged_ts.add(m.group(1))
    except OSError as e:
        logger.warning(f"[FLAGS] Error scanning results file: {e}")
    return len(state.flagged_ts)


def merge_results_txt(progress_file: Path, youtube_out: Path) -> int:
    """
    Adopt results.txt rows that are newer than progress.json (resume heal).

    Review-panel edits (add song / edit / clear / flag / re-identify) write
    results.txt immediately while progress.json only advanced on the next
    save_state(). A quit in between left results.txt ahead, and resuming
    from progress.json alone reverted those fixes on the next save — the
    "added song comes back as the old song" bug. save_state() writes both
    files together, so an in-sync pair merges as a no-op.

    Rules (results.txt mtime strictly newer than progress.json):
      - a blank file line never overwrites the "Unidentified" row label
        (the review flow keys off that label);
      - rows whose file text equals the progress value rendered into file
        text are already in sync and untouched;
      - everything else is adopted as-is (song text, "Processing...",
        or blank = cleared), and rows carrying real song text get their
        row->key binding rebuilt from the display (exact match).

    Returns the number of rows changed.
    """
    if not youtube_out.exists():
        return 0
    try:
        results_mtime = youtube_out.stat().st_mtime
        progress_mtime = progress_file.stat().st_mtime if progress_file.exists() else 0.0
        if results_mtime <= progress_mtime:
            return 0
    except OSError as e:
        logger.warning(f"[RESUME] Could not stat results/progress files: {e}")
        return 0

    import shared_utils
    merged = []
    try:
        with youtube_out.open("r", encoding="utf-8") as f:
            for raw in f.read().splitlines():
                lm = _TIMESTAMP_PATTERN.match(raw.strip())
                if not lm:
                    continue
                ts = format_timestamp_for_youtube(shared_utils.parse_ts(lm.group(1)))
                content, _flagged = _split_flag_marker(lm.group(2) or "")
                if content == "" and state.results.get(ts) == "Unidentified":
                    # Blank line is just how an auto-"Unidentified" row renders
                    # in results.txt; keep the label instead of adopting "".
                    continue
                if to_results_file_text(state.results.get(ts)) == content:
                    # In sync (unknown ts + blank line included: nothing to adopt)
                    continue
                state.results[ts] = content
                if content == "":
                    # Blanked row: drop the ownership binding the user's clear
                    # implied (same semantics as /update_result blanking)
                    state.results_keys.pop(ts, None)
                elif content != "Processing...":
                    _note_row_key(ts, display=content)
                merged.append(ts)
    except OSError as e:
        logger.warning(f"[RESUME] Error reading {youtube_out.name}: {e}")
        return 0

    if merged:
        logger.info(
            f"[RESUME] Adopted {len(merged)} results.txt row(s) newer than progress.json: "
            f"{', '.join(merged)}"
        )
    return len(merged)


_AUDIO_EXTS = ('m4a', 'opus', 'webm', 'mp3', 'mp4', 'ogg', 'wav', 'mka')

# Audio artifacts removable by /quit_session: the audio file itself (matched
# by "audio.*", which also covers audio.m4s and audio.*.progress.json download
# checkpoints) plus partial download leftovers. None of these patterns can
# match the user outputs results.txt / progress.json; the protected-names
# check below is belt-and-braces. .yt_dlp_cache is skipped, same as
# _remove_partial_downloads() in audio_utils.
_AUDIO_ARTIFACT_PATTERNS = ("audio.*", "*.aria2", "*.part", "*.ytdl", "*.temp")
_QUIT_PROTECTED_FILES = {"results.txt", "progress.json"}


def _find_audio_file() -> Optional[Path]:
    """Locate the downloaded audio file for the current session."""
    try:
        if state.audio_path:
            p = Path(state.audio_path)
            if p.exists():
                return p
        if state.results_file_path:
            parent = Path(state.results_file_path).parent
            for ext in _AUDIO_EXTS:
                candidate = parent / f"audio.{ext}"
                if candidate.exists():
                    return candidate
        if RUNS_DIR.exists():
            candidates = sorted(
                RUNS_DIR.glob("*/audio.*"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for candidate in candidates:
                if candidate.suffix.lower().lstrip('.') in _AUDIO_EXTS:
                    return candidate
    except OSError as e:
        logger.warning(f"[ACR_IDENTIFY] Error locating audio file: {e}")
    return None


def _delete_session_audio() -> int:
    """Delete the current session's local audio artifacts (files only).

    Fired by /quit_session when the review panel Quit button is clicked.
    Removes the downloaded audio, partial download leftovers and temp
    identification snippets. User outputs (results.txt, progress.json),
    the song DB json files and .yt_dlp_cache are never
    touched. Returns the number of files deleted.
    """
    deleted = 0

    # The audio file the identification pipeline recorded, when known.
    if state.audio_path:
        p = Path(state.audio_path)
        try:
            if p.exists():
                p.unlink()
                deleted += 1
        except OSError as e:
            logger.warning(f"[QUIT] Could not delete {p.name}: {e}")

    session_dir = None
    if state.results_file_path:
        session_dir = Path(state.results_file_path).parent
    elif state.snippets_dir:
        session_dir = Path(state.snippets_dir).parent

    if not session_dir or not session_dir.exists():
        logger.info(f"[QUIT] No session directory for audio cleanup (deleted={deleted}).")
        return deleted

    try:
        for pat in _AUDIO_ARTIFACT_PATTERNS:
            for stale in session_dir.glob(pat):
                if not stale.is_file() or stale.name == ".yt_dlp_cache":
                    continue
                if stale.name.lower() in _QUIT_PROTECTED_FILES:
                    continue
                try:
                    stale.unlink()
                    deleted += 1
                except OSError as e:
                    logger.warning(f"[QUIT] Could not delete {stale.name}: {e}")

        # Temporary identification snippets (seg_*.wav etc.); files only.
        snippets_dir = Path(state.snippets_dir) if state.snippets_dir else session_dir / "snippets"
        if snippets_dir.exists():
            for seg in snippets_dir.iterdir():
                if not seg.is_file():
                    continue
                try:
                    seg.unlink()
                    deleted += 1
                except OSError as e:
                    logger.warning(f"[QUIT] Could not delete {seg.name}: {e}")
    except Exception as e:
        logger.warning(f"[QUIT] Audio artifact cleanup failed: {e}")

    if deleted:
        logger.info(f"[QUIT] Deleted {deleted} local audio artifact file(s).")
    return deleted


def _summarize_identify_source(raw_hits: list, song=None, window=None, disabled=False, blocked=None) -> Dict[str, Any]:
    """Build one engine's side-by-side payload for the re-identify modal.

    Args:
        raw_hits: raw recognize dicts collected across windows (first = best).
        song: resolved DB display string, or None when no DB match.
        window: 1-based window index where the DB match was found.
        disabled: True when the engine was skipped via config.
        blocked: None, or a reason string when probing was cut short
            ("rate_limited", "quota_exceeded", or "cooldown" for a skip
            after an earlier rate limit was confirmed this process).
    """
    best = raw_hits[0] if raw_hits else None
    detail = best.get('detail') if isinstance(best, dict) else None
    candidates = best.get('candidates') if isinstance(best, dict) else None
    raw_title = best.get('title') if isinstance(best, dict) else None
    raw_artist = best.get('artist') if isinstance(best, dict) else None
    # Shazam detail carries title/artist too; fall back to it when present.
    if (not raw_title or not raw_artist) and isinstance(detail, dict):
        raw_title = raw_title or detail.get('title')
        raw_artist = raw_artist or detail.get('artist')
    return {
        "song": song,
        "window": window,
        "detail": detail,
        "candidates": candidates,
        "raw_title": raw_title,
        "raw_artist": raw_artist,
        "raw_windows": len(raw_hits),
        "disabled": disabled,
        "blocked": blocked,
    }


def _compact_ident_summary(summary: Dict[str, Any]) -> Dict[str, Any]:
    """Reduce an engine payload to the fields the re-identify modal renders."""
    detail = summary.get("detail")
    if isinstance(detail, dict):
        detail = {
            k: v for k, v in detail.items()
            if k in ("title", "artist", "track_id", "album", "score",
                     "release_date", "play_offset_ms")
        }
    return {
        "song": summary.get("song"),
        "window": summary.get("window"),
        "detail": detail,
        "raw_title": summary.get("raw_title"),
        "raw_artist": summary.get("raw_artist"),
        "raw_windows": summary.get("raw_windows", 0),
        "disabled": bool(summary.get("disabled")),
        "blocked": summary.get("blocked"),
    }


def _ident_cache_entry(ts: str, gap: float) -> Dict[str, Any]:
    """Get (or create) the cache entry for a row, invalidating on gap change."""
    entry = _ident_cache.get(ts)
    if not entry or entry.get("gap") != gap:
        entry = {"gap": gap, "results": {engine: None for engine in IDENT_ENGINES}}
        _ident_cache[ts] = entry
    return entry


def cache_ident_result(ts: str, gap: float, engine: str, summary: Dict[str, Any]) -> None:
    """Store one engine's answer for a row (auto pass or /identify_all)."""
    if not ts or engine not in IDENT_ENGINES:
        return
    try:
        _ident_cache_entry(ts, gap)["results"][engine] = _compact_ident_summary(summary)
    except Exception as e:
        logger.warning(f"[IDENT_CACHE] Could not cache {engine} for '{ts}': {e}")


def note_ident_limit(engine: str, blocked: str, ts: str = None) -> None:
    """Queue a browser toast when an auto-pass engine reports a rate limit.

    Enqueued on every report (no dedupe) — /status drains the queue, so each
    event yields exactly one toast. Only the auto pass feeds this path;
    /identify_all uses cache_ident_result() directly and keeps its modal
    badges instead.
    """
    messages = {
        ("ncm", "cooldown"): (
            "⚠️ NetEase risk-control — NetEase paused this session; falling back to AHA Music / ACRCloud",
            "#ef6c00",
        ),
        ("ncm", "rate_limited"): (
            "⚠️ NetEase risk-control — NetEase paused this session; falling back to AHA Music / ACRCloud",
            "#ef6c00",
        ),
        ("aha", "rate_limited"): (
            "⚠️ AHA Music rate-limited (HTTP 429) during auto identification — falling back to ACRCloud",
            "#e65100",
        ),
        ("acrcloud", "quota_exceeded"): (
            "⚠️ ACRCloud quota exceeded (code 3003) during auto identification — no more ACR calls this session",
            "#c62828",
        ),
    }
    entry = messages.get((engine, blocked))
    if not entry:
        return
    msg, color = entry
    with _ALERTS_LOCK:
        state.ident_alerts.append({
            "msg": msg, "color": color, "engine": engine,
            "blocked": blocked, "ts": ts,
        })


def record_auto_ident_result(
    ts: str, gap: float, engine: str, raw_hits: list,
    song=None, window=None, disabled: bool = False, blocked=None,
) -> None:
    """Callback from identifier.identify_song(): record each phase that ran."""
    try:
        if blocked:
            note_ident_limit(engine, blocked, ts)
        # The auto pass short-circuits: the engine that reports a song is the
        # one that supplied this row's displayed result (hover provenance).
        if song and engine in IDENT_ENGINES:
            state.row_sources[ts] = engine
        summary = _summarize_identify_source(
            raw_hits or [], song=song, window=window,
            disabled=disabled, blocked=blocked,
        )
        cache_ident_result(ts, gap, engine, summary)
    except Exception as e:
        logger.warning(f"[IDENT_CACHE] Auto callback failed for '{ts}'/{engine}: {e}")


def cached_ident_results(ts: str, gap: float, fresh: bool = False, order=None):
    """Return (cached_results, missing_engines) for a row.

    A cached "no match" or error state still counts as answered — only engines
    with an empty slot are queried again. Rescan (fresh=1) ignores the cache.
    ``missing`` follows ``order`` (normalized permutation of IDENT_ENGINES;
    defaults to the server's current engine_order).
    """
    if order is None:
        order = normalize_engine_order(state.engine_order)
    else:
        order = normalize_engine_order(order)
    entry = None if fresh else _ident_cache.get(ts)
    if entry and entry.get("gap") == gap:
        cached = {engine: entry["results"].get(engine) for engine in IDENT_ENGINES}
    else:
        cached = {engine: None for engine in IDENT_ENGINES}
    missing = [engine for engine in order if cached.get(engine) is None]
    return cached, missing


# In-flight /identify_all jobs for progress polling: job_id -> dict with
# ts / done / window (windows finished) / total / found (engine -> bool) /
# results / error / cancelled / task. Finished jobs are pruned lazily.
_identify_jobs: Dict[str, Dict[str, Any]] = {}
_IDENTIFY_JOB_TTL = 600.0  # seconds


def _prune_identify_jobs(now: Optional[float] = None) -> None:
    """Drop finished identify jobs older than _IDENTIFY_JOB_TTL."""
    now = now if now is not None else time.time()
    stale = [
        jid for jid, j in _identify_jobs.items()
        if j.get("done") and now - j.get("finished_at", now) > _IDENTIFY_JOB_TTL
    ]
    for jid in stale:
        _identify_jobs.pop(jid, None)


def _prepare_identify_all(ts: str):
    """Validate ts/audio and compute the gap for the /identify_all* endpoints.

    Returns:
        Tuple (prep, error) where prep is
        {"current_sec", "gap", "audio_path"} or None when error is set.
    """
    try:
        import shared_utils
        current_sec = shared_utils.parse_ts(ts)
    except Exception as e:
        logger.warning(f"[IDENTIFY_ALL] Invalid timestamp '{ts}': {e}")
        return None, "invalid ts"

    audio_path = _find_audio_file()
    if not audio_path:
        return None, "audio file not available (server may have cleaned it up)"

    # Determine the gap length: a recorded END (live marking) is the
    # segment's real end and wins; otherwise the next mark; fall back to 60s
    # for the last row.
    gap = 60.0
    has_gap_end = False
    try:
        import shared_utils
        end_ts = state.gap_ends.get(ts)
        if end_ts:
            end_gap = shared_utils.parse_ts(end_ts) - current_sec
            if end_gap > 0:
                gap = end_gap
                has_gap_end = True
        if not has_gap_end:
            sorted_keys = sorted(state.results.keys(), key=shared_utils.parse_ts)
            if ts in sorted_keys:
                idx = sorted_keys.index(ts)
                if idx + 1 < len(sorted_keys):
                    gap = shared_utils.parse_ts(sorted_keys[idx + 1]) - current_sec
    except Exception as e:
        logger.warning(f"[IDENTIFY_ALL] Error computing gap for '{ts}': {e}")
    if gap <= 0:
        gap = 60.0
    # The auto pass recorded the exact gap it used for this row; reuse it so
    # the sliding windows (and the identification cache) line up perfectly.
    # A recorded END outranks it (the END queue branch also clears row_gaps).
    if not has_gap_end:
        gap = state.row_gaps.get(ts, gap)
    return {"current_sec": current_sec, "gap": gap, "audio_path": audio_path}, None


async def _run_identify_all_job(job_id: str, ts: str, prep: Dict[str, Any]) -> None:
    """Background worker for /identify_all_start: fills the job dict.

    Only engines listed in job["query_engines"] are asked; the rest are
    served from this session's identification cache. Results are merged and
    written back to the cache on completion.
    """
    job = _identify_jobs.get(job_id)
    if not job:
        return
    query_engines = set(job.get("query_engines") or IDENT_ENGINES)
    kept = dict(job.get("cached") or {})
    stop_event = threading.Event()
    job["stop_event"] = stop_event
    all_futures: set = set()

    def _consume_done(fut):
        """Cancel/consume detached engine tasks without warning noise."""
        try:
            if not fut.cancelled():
                fut.exception()
        except Exception:
            pass

    try:
        from shazam_client import ShazamRateLimitedError, create_shazam_client
        from identifier import (
            _extract_audio_segment,
            _recognize_shazam_snippet,
            _recognize_ncm_snippet,
            _recognize_aha_snippet,
            _recognize_acrcloud_snippet,
        )
        import aha_api
        from aha_api import AhaRateLimitedError
        import ncm_api
        from ncm_api import NcmThrottledError
        import acrcloud
        from acrcloud import AcrQuotaExceededError
        from config import AHA_CONFIG, NCM_CONFIG
    except Exception as e:
        logger.warning(f"[IDENTIFY_ALL] Identify backend unavailable: {e}")
        job["done"] = True
        job["error"] = "identify backend unavailable"
        job["finished_at"] = time.time()
        release_ident_slot()
        return

    try:
        import shared_utils
        current_sec = prep["current_sec"]
        gap = prep["gap"]
        audio_path = prep["audio_path"]
        snippets_dir = Path(state.snippets_dir) if state.snippets_dir else audio_path.parent / "snippets"
        snippets_dir.mkdir(parents=True, exist_ok=True)

        shazam = create_shazam_client(language='ja-JP', endpoint_country='JP')
        shazam_en = create_shazam_client(language='en-US', endpoint_country='US')
        sliding_windows = shared_utils.get_optimal_sliding_windows(gap)
        job["total"] = len(sliding_windows)
        logger.info(f"[IDENTIFY_ALL] {ts} (start={current_sec:.1f}s gap={gap:.1f}s windows={len(sliding_windows)})")

        ncm_enabled = NCM_CONFIG.get('enabled', True)
        if not ncm_enabled:
            logger.debug(f"[IDENTIFY_ALL] {ts} NetEase disabled via config, skipping")
        # NetEase risk-control cooldown, shared with the auto pass.
        ncm_cooling = ncm_api.rate_limited()
        if ncm_cooling:
            logger.warning(f"[IDENTIFY_ALL] {ts} NetEase in cooldown — skipping without CLI call")
        aha_enabled = AHA_CONFIG.get('enabled', True)
        if not aha_enabled:
            logger.debug(f"[IDENTIFY_ALL] {ts} AHA disabled via config, skipping")
        # AHA in-process stop-flag: true once a full 429 ladder was confirmed
        # anywhere in this process (auto pass or an earlier sweep). A fresh
        # scan clears it in handle_identify_all_start.
        aha_rate_limited = aha_api.rate_limited()
        if aha_rate_limited:
            logger.warning(f"[IDENTIFY_ALL] {ts} AHA rate-limited earlier this process — skipping without HTTP")
        # ACR in-process quota stop-flag: true once code 3003 was confirmed
        # anywhere in this process (auto path or this sweep).
        acr_quota_exhausted = acrcloud.quota_exhausted()
        # Safety net for a 429 escaping _recognize_shazam_snippet (which now
        # waits and retries 429s itself). If set, stops re-asking Shazam in
        # the remaining windows of this sweep, like AHA's cooldown.
        shazam_rate_limited = False

        shazam_raw: list = []
        ncm_raw: list = []
        aha_raw: list = []
        acr_raw: list = []
        found = {engine: None for engine in IDENT_ENGINES}
        found_window = {engine: None for engine in IDENT_ENGINES}

        def _satisfied(label: str) -> bool:
            """An engine is done when it matched, was skipped, or is blocked."""
            if found[label]:
                return True
            if label not in query_engines:  # served from cache
                return True
            if label == "shazam" and shazam_rate_limited:
                return True
            if label == "ncm" and (not ncm_enabled or ncm_cooling):
                return True
            if label == "aha" and (not aha_enabled or aha_rate_limited):
                return True
            if label == "acrcloud" and acr_quota_exhausted:
                return True
            return False

        for i, (offset, d) in enumerate(sliding_windows):
            if all(_satisfied(label) for label in IDENT_ENGINES):
                break
            logger.info(
                " [IDENTIFY_ALL] Window %d/%d: extract @ %.1fs (offset +%.1fs, dur %.1fs)",
                i + 1, len(sliding_windows), current_sec + offset, offset, d,
            )
            temp_name = snippets_dir / f"seg_all_row_{int(time.time() * 1000)}_{i}.wav"
            # Live per-engine status for the progress modal. "Matched"
            # engines keep their matched state across later windows.
            job["window"] = i + 1
            job["scan_sec"] = current_sec + offset
            job["stage"] = "extracting"
            prev_engines = job.get("engines", {})
            def _carried(label):
                """Keep a matched engine's full status (incl. its window #)."""
                if found[label]:
                    prev = prev_engines.get(label) or {}
                    return {"status": "matched", "window": prev.get("window")}
                if label not in query_engines:
                    cached = kept.get(label) or {}
                    if cached.get("song"):
                        return {"status": "matched", "window": cached.get("window")}
                    return {"status": "no-match"}
                return {"status": "waiting"}
            def _shazam_slot():
                if shazam_rate_limited:
                    return {"status": "rate_limited"}
                return _carried("shazam")
            def _ncm_slot():
                if not ncm_enabled:
                    return {"status": "disabled"}
                if ncm_cooling:
                    return {"status": "cooldown"}
                return _carried("ncm")
            def _aha_slot():
                if not aha_enabled:
                    return {"status": "disabled"}
                if aha_rate_limited:
                    return {"status": "rate_limited"}
                return _carried("aha")
            def _acr_slot():
                if acr_quota_exhausted:
                    return {"status": "quota_exceeded"}
                return _carried("acrcloud")
            job["engines"] = {
                "shazam": _shazam_slot(),
                "ncm": _ncm_slot(),
                "aha": _aha_slot(),
                "acrcloud": _acr_slot(),
            }
            try:
                ok = await _extract_audio_segment(
                    audio_path, current_sec, offset, d, temp_name
                )
                if not ok:
                    logger.debug(f"[IDENTIFY_ALL] {ts} window {i + 1}: extraction failed, skipping")
                    continue

                job["stage"] = "querying"
                tasks = {}
                if "shazam" in query_engines and not found["shazam"] and not shazam_rate_limited:
                    fut = asyncio.ensure_future(_recognize_shazam_snippet(shazam, shazam_en, temp_name, collect_raw=shazam_raw))
                    tasks[fut] = "shazam"
                    job["engines"]["shazam"] = {"status": "running"}
                if "ncm" in query_engines and ncm_enabled and not found["ncm"] and not ncm_cooling:
                    fut = asyncio.ensure_future(_recognize_ncm_snippet(
                        shazam_en, temp_name, collect_raw=ncm_raw, stop_event=stop_event
                    ))
                    tasks[fut] = "ncm"
                    job["engines"]["ncm"] = {"status": "running"}
                if "aha" in query_engines and aha_enabled and not found["aha"] and not aha_rate_limited:
                    fut = asyncio.ensure_future(_recognize_aha_snippet(
                        shazam_en, temp_name, collect_raw=aha_raw, stop_event=stop_event
                    ))
                    tasks[fut] = "aha"
                    job["engines"]["aha"] = {"status": "running"}
                if "acrcloud" in query_engines and not found["acrcloud"] and not acr_quota_exhausted:
                    fut = asyncio.ensure_future(_recognize_acrcloud_snippet(shazam_en, temp_name, collect_raw=acr_raw))
                    tasks[fut] = "acrcloud"
                    job["engines"]["acrcloud"] = {"status": "running"}
                if not tasks:
                    break
                all_futures.update(tasks)

                # Resolve engines one-by-one so the progress modal updates
                # as each request finishes, not only after the whole window.
                pending = set(tasks.keys())
                while pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    for fut in done:
                        label = tasks[fut]
                        try:
                            outcome = fut.result()
                        except NcmThrottledError as e:
                            # Risk-control signal (e.g. -460): stop asking
                            # NetEase for the rest of this sweep and let AHA
                            # / ACRCloud answer instead. Never retry into a ban.
                            if not ncm_api.rate_limited():
                                ncm_api.mark_cooldown(str(e))
                            ncm_cooling = True
                            job["engines"][label] = {"status": "cooldown"}
                            logger.warning(
                                f"[IDENTIFY_ALL] {ts} NetEase throttled ({e.reason}) — skipping remaining NetEase windows"
                            )
                            continue
                        except ShazamRateLimitedError as e:
                            # Safety net: recognize() now waits and retries a
                            # 429 itself. If one still escapes, skip the
                            # remaining Shazam windows so other engines can
                            # answer this sweep.
                            shazam_rate_limited = True
                            job["engines"][label] = {"status": "rate_limited"}
                            logger.warning(
                                f"[IDENTIFY_ALL] {ts} Shazam rate-limited ({e}) — skipping remaining Shazam windows this sweep"
                            )
                            continue
                        except AhaRateLimitedError as e:
                            # Server is 429-ing everything now. Record the
                            # process-wide cooldown and stop firing AHA for
                            # the rest of this sweep. Only a fresh scan
                            # clears the flag and re-tests the endpoint.
                            aha_api.mark_rate_limited()
                            aha_rate_limited = True
                            job["engines"][label] = {"status": "rate_limited"}
                            logger.warning(
                                f"[IDENTIFY_ALL] {ts} AHA rate-limited (HTTP 429 x{e.attempts}) — skipping remaining AHA windows this sweep"
                            )
                            continue
                        except AcrQuotaExceededError as e:
                            # Account limit confirmed: stop firing ACR for
                            # the remaining windows of THIS sweep; the
                            # module flag now blocks every later call in
                            # this process (next sweeps skip without
                            # spending a single request).
                            acr_quota_exhausted = True
                            acrcloud._quota_exhausted = True
                            job["engines"][label] = {"status": "quota_exceeded"}
                            logger.warning(
                                f"[IDENTIFY_ALL] {ts} ACRCloud quota exceeded (code {e.code}) — skipping remaining ACR windows this sweep"
                            )
                            continue
                        except Exception as e:
                            logger.warning(f"[IDENTIFY_ALL] {ts} {label} window {i + 1} error: {e}")
                            job["engines"][label] = {"status": "error"}
                            continue
                        if outcome and outcome != "Unidentified":
                            found[label] = outcome
                            found_window[label] = i + 1
                            job["engines"][label] = {"status": "matched", "window": i + 1}
                            logger.info(f"[IDENTIFY_ALL] {ts} {label.upper()} SUCCESS on window {i + 1}: {outcome}")
                        else:
                            job["engines"][label] = {"status": "no-match"}
                            logger.debug(f"[IDENTIFY_ALL] {ts} {label} no DB match on window {i + 1}")
                        job["found"] = {k: bool(v) for k, v in found.items()}
            finally:
                try:
                    if temp_name.exists():
                        temp_name.unlink()
                except OSError:
                    pass
            job["windows_done"] = i + 1

        fresh = {
            "shazam": _summarize_identify_source(
                shazam_raw, found["shazam"], found_window["shazam"],
                blocked="rate_limited" if shazam_rate_limited else None,
            ),
            "ncm": _summarize_identify_source(
                ncm_raw, found["ncm"], found_window["ncm"],
                disabled=not ncm_enabled,
                blocked="cooldown" if ncm_cooling else None,
            ),
            "aha": _summarize_identify_source(aha_raw, found["aha"], found_window["aha"], disabled=not aha_enabled, blocked="rate_limited" if aha_rate_limited else None),
            "acrcloud": _summarize_identify_source(acr_raw, found["acrcloud"], found_window["acrcloud"], blocked="quota_exceeded" if acr_quota_exhausted else None),
        }
        # Keep already-answered engines; leave never-tried slots as None so
        # the next click advances to the next engine in the pipeline.
        merged = {}
        for label in IDENT_ENGINES:
            if label in query_engines:
                merged[label] = _compact_ident_summary(fresh[label])
            else:
                merged[label] = kept.get(label)
        job["results"] = merged
        _ident_cache_entry(ts, gap)["results"] = dict(merged)
        _, job["remaining_engines"] = cached_ident_results(ts, gap, order=job.get("engine_order"))
        logger.info(
            f"[IDENTIFY_ALL] {ts} done: shazam={found['shazam']!r} ncm={found['ncm']!r} aha={found['aha']!r} acrcloud={found['acrcloud']!r}"
            + (f" (shazam rate-limited)" if shazam_rate_limited else "")
            + (f" (ncm cooling)" if ncm_cooling else "")
            + (f" (aha rate-limited)" if aha_rate_limited else "")
            + (f" (acr quota-exceeded)" if acr_quota_exhausted else "")
        )
    except asyncio.CancelledError:
        logger.info(f"[IDENTIFY_ALL] {ts} job {job_id} cancelled")
        job["done"] = True
        job["cancelled"] = True
        raise
    except Exception as e:
        logger.warning(f"[IDENTIFY_ALL] Unexpected error for '{ts}': {e}")
        job["error"] = str(e)
    finally:
        # A cancelled/failed job must not leave detached engine tasks (and
        # their HTTP retries) running. Cancel them and signal the AHA
        # ladder's stop event before freeing the single-flight slot.
        for fut in list(all_futures):
            if not fut.done():
                fut.cancel()
                fut.add_done_callback(_consume_done)
        stop_event.set()
        release_ident_slot()
        job["done"] = True
        job["finished_at"] = time.time()


async def handle_set_engine_order(request: web.Request) -> web.Response:
    """Handle /set_engine_order - update the live engine pipeline order.

    The browser panel keeps the authoritative pref in localStorage and
    POSTs/GETs it here (best-effort) so the in-process auto pass and other
    clients see the same order for the rest of this session. Query param:
    order=acrcloud,shazam,... (normalized; unknown/missing engines fixed up).
    """
    order_param = request.query.get('order')
    if not order_param:
        return await _json_response({
            "status": "error", "msg": "missing order",
            "engine_order": list(state.engine_order),
        })
    state.engine_order = list(normalize_engine_order(order_param))
    logger.info(f"[ENGINE_ORDER] pipeline order set to: {' -> '.join(state.engine_order)}")
    return await _json_response({"status": "ok", "engine_order": list(state.engine_order)})


async def handle_identify_all_start(request: web.Request) -> web.Response:
    """Handle /identify_all_start - advance a row one engine along the pipeline.

    Default: query only the FIRST engine in the effective engine order
    (``order`` param if given, else the server's current engine_order;
    default shazam -> ncm -> aha -> acrcloud) that has no cached answer
    this session. Each finished job writes its answer to the cache, so
    clicking again naturally advances to the next engine. When all
    engines are answered the job is returned done with from_cache=true.

    Query params:
        ts: Timestamp of the row to identify (e.g. "1:30")
        fresh: "1" to bypass the cache and ask all engines again
        order: Comma-separated engine order (user-reordered in the panel)
    """
    ts = request.query.get('ts')
    if not ts:
        return await _json_response({"status": "error", "msg": "missing ts"})

    prep, error = _prepare_identify_all(ts)
    if error:
        return await _json_response({"status": "error", "msg": error})

    try:
        import shared_utils
        total = len(shared_utils.get_optimal_sliding_windows(prep["gap"]))
    except Exception as e:
        logger.warning(f"[IDENTIFY_ALL] Error computing windows for '{ts}': {e}")
        return await _json_response({"status": "error", "msg": "cannot compute windows"})

    try:
        from config import AHA_CONFIG, NCM_CONFIG
        aha_enabled = AHA_CONFIG.get('enabled', True)
        ncm_enabled = NCM_CONFIG.get('enabled', True)
    except Exception:
        aha_enabled = True
        ncm_enabled = True
    try:
        import aha_api
        import ncm_api
        import acrcloud
    except Exception:
        aha_api = None
        ncm_api = None
        acrcloud = None

    fresh = str(request.query.get('fresh', '')).lower() in ('1', 'true', 'yes')
    order_param = request.query.get('order')
    if order_param:
        engine_order = list(normalize_engine_order(order_param))
    else:
        engine_order = list(normalize_engine_order(state.engine_order))
    cached, missing = cached_ident_results(ts, prep["gap"], fresh=fresh, order=engine_order)

    # Engines that are disabled or already known-blocked never spend a
    # request, so treat them as answered and let the pipeline move past them.
    if not ncm_enabled and "ncm" in missing:
        missing.remove("ncm")
        cached["ncm"] = _compact_ident_summary(_summarize_identify_source([], disabled=True))
    if not fresh and "ncm" in missing and ncm_api is not None and ncm_api.rate_limited():
        missing.remove("ncm")
        cached["ncm"] = _compact_ident_summary(_summarize_identify_source([], blocked="cooldown"))
    if not aha_enabled and "aha" in missing:
        missing.remove("aha")
        cached["aha"] = _compact_ident_summary(_summarize_identify_source([], disabled=True))
    if not fresh and "aha" in missing and aha_api is not None and aha_api.rate_limited():
        # A fresh scan re-tests AHA below, so only pre-skip for normal clicks.
        missing.remove("aha")
        cached["aha"] = _compact_ident_summary(_summarize_identify_source([], blocked="cooldown"))
    if "acrcloud" in missing and acrcloud is not None and acrcloud.quota_exhausted():
        missing.remove("acrcloud")
        cached["acrcloud"] = _compact_ident_summary(_summarize_identify_source([], blocked="quota_exceeded"))

    # Staged pipeline: one click spends at most one engine. fresh=1 keeps the
    # old "ask everything" behavior for an explicit full rescan.
    if not fresh and len(missing) > 1:
        missing = [missing[0]]
        logger.info(f"[IDENTIFY_ALL] {ts} staged pipeline: only querying {missing[0]} this click")

    # Only real engine work needs the slot; fully cached clicks stay instant.
    if missing and not try_acquire_ident_slot():
        logger.info(f"[IDENTIFY_ALL] {ts} busy — another identification sweep is running")
        return await _json_response({
            "status": "busy",
            "msg": "another identification is running — try again shortly",
        })

    _prune_identify_jobs()
    job_id = uuid.uuid4().hex[:12]
    job: Dict[str, Any] = {
        "ts": ts, "done": False, "window": 0, "total": total,
        "windows_done": 0, "stage": "starting", "scan_sec": None,
        "engines": {engine: {"status": "waiting"} for engine in IDENT_ENGINES},
        "aha_enabled": aha_enabled,
        "ncm_enabled": ncm_enabled,
        "found": {engine: False for engine in IDENT_ENGINES},
        "results": None, "error": None, "cancelled": False,
        "cached": cached, "query_engines": missing, "from_cache": False,
        "engine_order": engine_order,
        "started_at": time.time(),
    }
    _identify_jobs[job_id] = job

    if not missing:
        # Every engine already answered this session: no ffmpeg, no network.
        job["done"] = True
        job["finished_at"] = time.time()
        job["results"] = {label: cached[label] for label in engine_order}
        job["from_cache"] = True
        job["stage"] = "cached"
        job["engines"] = {
            label: ({"status": "matched", "window": cached[label].get("window")}
                    if cached[label] and cached[label].get("song") else {"status": "no-match"})
            for label in IDENT_ENGINES
        }
        job["found"] = {
            label: bool(cached[label] and cached[label].get("song"))
            for label in IDENT_ENGINES
        }
        job["remaining_engines"] = []
        logger.info(f"[IDENTIFY_ALL] {ts} job {job_id} served from session cache (no engine calls)")
    else:
        if fresh:
            # Explicit rescan overrides process-wide engine cooldowns.
            # Done after winning the slot so a "busy" request can't clear it.
            import aha_api
            import ncm_api
            aha_api.clear_rate_limit()
            ncm_api.clear_cooldown()
        try:
            task = asyncio.create_task(_run_identify_all_job(job_id, ts, prep))
        except Exception:
            release_ident_slot()
            raise
        job["task"] = task
        logger.info(
            f"[IDENTIFY_ALL] {ts} job {job_id} started ({total} windows, "
            f"querying {','.join(missing)})"
        )
    return await _json_response({
        "status": "ok", "job": job_id, "ts": ts, "total": total,
        "aha_enabled": aha_enabled, "from_cache": job["from_cache"],
        "engine": missing[0] if missing else None,
        "engine_order": engine_order,
    })


async def handle_identify_all_job(request: web.Request) -> web.Response:
    """Handle /identify_all_job - poll a background identify job.

    Query params:
        job: Job id returned by /identify_all_start
    """
    job_id = request.query.get('job')
    job = _identify_jobs.get(job_id) if job_id else None
    if not job:
        return await _json_response({"status": "error", "msg": "unknown job"})
    payload: Dict[str, Any] = {
        "status": "ok", "done": job["done"], "ts": job["ts"],
        "window": job["window"], "total": job["total"], "found": job["found"],
        "windows_done": job.get("windows_done", 0),
        "stage": job.get("stage", ""),
        "scan_sec": job.get("scan_sec"),
        "engines": job.get("engines", {}),
        "aha_enabled": job.get("aha_enabled", True),
        "ncm_enabled": job.get("ncm_enabled", True),
        "from_cache": bool(job.get("from_cache")),
        "remaining_engines": job.get("remaining_engines", []),
        "engine": (job.get("query_engines") or [None])[0],
        "engine_order": job.get("engine_order") or list(state.engine_order),
    }
    if job.get("error"):
        payload["job_error"] = job["error"]
    if job.get("cancelled"):
        payload["cancelled"] = True
    if job["done"] and job.get("results") is not None:
        payload["results"] = job["results"]
    return await _json_response(payload)


async def handle_identify_all_cancel(request: web.Request) -> web.Response:
    """Handle /identify_all_cancel - cancel a background identify job.

    Query params:
        job: Job id returned by /identify_all_start
    """
    job_id = request.query.get('job')
    job = _identify_jobs.get(job_id) if job_id else None
    if not job:
        return await _json_response({"status": "ok", "msg": "unknown job"})
    # Signal the in-flight AHA ladder first: asyncio.to_thread can't kill a
    # thread mid-backoff, so the retry loop checks this event between POSTs.
    stop_event = job.get("stop_event")
    if stop_event is not None:
        stop_event.set()
    task = job.get("task")
    try:
        if task and not task.done():
            task.cancel()
    except Exception as e:
        logger.warning(f"[IDENTIFY_ALL] Error cancelling job {job_id}: {e}")
    job["cancelled"] = True
    return await _json_response({"status": "ok"})


async def handle_toggle_flag(request: web.Request) -> web.Response:
    """Handle /toggle_flag endpoint - flag/unflag a row for manual review.

    Appends (or strips) a trailing 🚩 marker on the row's line in results.txt.
    Query params:
        ts: Timestamp of the row (e.g. "1:30")
        flag: "1" to flag, "0" to unflag (default "1")
    """
    ts = request.query.get('ts')
    if not ts or not state.results_file_path:
        return await _json_response({"status": "error", "msg": "missing params"})

    want_flag = request.query.get('flag', '1') not in ('0', 'false', 'no', 'off')

    try:
        import shared_utils
        filepath = Path(state.results_file_path)
        filepath.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        if filepath.exists():
            with open(filepath, "r", encoding="utf-8") as f:
                lines = f.readlines()

        new_lines = []
        matched = False
        for line in lines:
            stripped = line.rstrip('\n').rstrip('\r')
            m = _TIMESTAMP_PATTERN.match(stripped)
            if m and m.group(1) == ts and not matched:
                matched = True
                canonical, _ = _split_flag_marker(m.group(2) or "")
                if want_flag:
                    new_content = f"{canonical} {FLAG_MARKER}" if canonical else FLAG_MARKER
                    state.flagged_ts.add(ts)
                else:
                    new_content = canonical
                    state.flagged_ts.discard(ts)
                # Keep in-memory results canonical so save_state() re-applies the marker itself
                state.results[ts] = canonical
                new_lines.append(f"{ts} {new_content}\n" if new_content else f"{ts}\n")
            else:
                new_lines.append(line if line.endswith('\n') else line + '\n')

        if not matched:
            if want_flag:
                new_lines.append(f"{ts} {FLAG_MARKER}\n")
                state.flagged_ts.add(ts)
                state.results.setdefault(ts, "")

                def _get_ts(l):
                    m = _TIMESTAMP_PATTERN.match(l.strip())
                    return shared_utils.parse_ts(m.group(1)) if m else 0.0
                new_lines.sort(key=_get_ts)
            else:
                state.flagged_ts.discard(ts)

        with _STATE_FILES_LOCK:
            with open(filepath, "w", encoding="utf-8", newline='') as f:
                f.writelines(new_lines)

        # Commit the flag + result state to progress.json so a quit directly
        # after toggling keeps the flag.
        save_progress_file()
        refresh_bilibili_results()
        logger.info(f"[FLAG] {ts} flagged={want_flag}")
        return await _json_response({"status": "ok", "flagged": want_flag})
    except OSError as e:
        logger.warning(f"[FLAG] File error for '{ts}': {e}")
        return await _json_response({"status": "error", "msg": str(e)})
    except Exception as e:
        logger.warning(f"[FLAG] Unexpected error for '{ts}': {e}")
        return await _json_response({"status": "error", "msg": str(e)})


def create_app() -> web.Application:
    """Create and configure the aiohttp application."""
    app = web.Application()

    # Add CORS middleware
    @web.middleware
    async def cors_middleware(request: web.Request, handler):
        if request.method == 'OPTIONS':
            return web.Response(headers=_cors_headers())
        return await handler(request)

    app.middlewares.append(cors_middleware)

    # Register routes
    app.router.add_get('/add_mark', handle_add_mark)
    app.router.add_get('/status', handle_status)
    app.router.add_get('/results_file', handle_results_file)
    app.router.add_get('/append_bili_meta', handle_append_bili_meta)
    app.router.add_get('/review_done', handle_review_done)
    app.router.add_get('/open_editor', handle_open_editor)
    app.router.add_get('/close_review', handle_close_review)
    app.router.add_get('/quit_session', handle_quit_session)
    app.router.add_get('/song_lists', handle_song_lists)
    app.router.add_get('/get_song_data', handle_get_song_data)
    app.router.add_get('/musicbrainz_search', handle_musicbrainz_search)
    app.router.add_get('/musicbrainz_detail', handle_musicbrainz_detail)
    app.router.add_get('/songs_search', handle_songs_search)
    app.router.add_get('/update_result', handle_update_result)
    app.router.add_get('/delete_result', handle_delete_result)
    app.router.add_get('/song_key_from_display', handle_song_key_from_display)
    app.router.add_get('/set_engine_order', handle_set_engine_order)
    app.router.add_get('/identify_all_start', handle_identify_all_start)
    app.router.add_get('/identify_all_job', handle_identify_all_job)
    app.router.add_get('/identify_all_cancel', handle_identify_all_cancel)
    app.router.add_get('/toggle_flag', handle_toggle_flag)
    app.router.add_post('/update_song_vars', handle_update_song_vars)

    return app


def start_server():
    """Start the HTTP server (blocking)."""
    app = create_app()
    web.run_app(app, host='0.0.0.0', port=PORT, print=None)


def run_server_thread():
    """Run the server in a daemon thread."""
    import threading
    threading.Thread(target=start_server, daemon=True).start()
