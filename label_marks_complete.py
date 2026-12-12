"""
JRPD Live Marker - Main Entry Point
Coordinates song identification for YouTube videos.

Usage: python label_marks_complete.py [VIDEO_ID]
"""
import asyncio
import sys
import os
import json
import subprocess
from pathlib import Path
import logging
import threading

# Setup logging FIRST before any other imports
from config import setup_logging
logger = setup_logging()

# Muffle internal decoder and network logs AFTER our setup
logging.getLogger("shazamio").setLevel(logging.WARNING)
logging.getLogger("shazamio.request").setLevel(logging.WARNING)
logging.getLogger("shazamio_core").setLevel(logging.WARNING)
logging.getLogger("aiohttp.client").setLevel(logging.WARNING)
logging.getLogger("symphonia_bundle_mp3").setLevel(logging.WARNING)
logging.getLogger("symphonia_bundle_mp4").setLevel(logging.WARNING)

# Force UTF-8 for Windows Console
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', line_buffering=True)

from shazam_client import create_shazam_client

# Import our modules
from config import PORT, RUNS_DIR, runtime
import shared_utils
from audio_utils import (
    ensure_audio,
    format_timestamp_for_youtube,
    get_bilibili_video_meta,
    is_bilibili_video_id,
)
from song_db import load_all_databases
from identifier import identify_song
from server import start_server
import server


def parse_args():
    """Parse command line arguments."""
    from audio_utils import video_session_key
    args = sys.argv[1:]
    if args:
        runtime.VIDEO_ID = video_session_key(args[0])
    else:
        runtime.VIDEO_ID = "default"


async def main():
    """Main entry point."""
    parse_args()
    load_all_databases()

    video_dir = RUNS_DIR / runtime.VIDEO_ID
    video_dir.mkdir(parents=True, exist_ok=True)
    progress_file = video_dir / "progress.json"
    youtube_out = video_dir / "results.txt"
    server.state.results_file_path = str(youtube_out)
    snippets_dir = video_dir / "snippets"
    if not snippets_dir.exists():
        snippets_dir.mkdir()

    # Restore previous progress BEFORE starting the HTTP server, so no request
    # can touch state.results while it is being loaded.
    insertion_order = []
    if progress_file.exists():
        with progress_file.open("r", encoding="utf-8") as f:
            raw_data = json.load(f)
        # New format: {"results": {ts: display}, "keys": {ts: song_key}}
        # Legacy format: flat {ts: display}
        if isinstance(raw_data, dict) and "results" in raw_data and isinstance(raw_data["results"], dict):
            raw_results = raw_data.get("results") or {}
            raw_keys = raw_data.get("keys") or {}
            raw_gap_ends = raw_data.get("gap_ends") or {}
        else:
            raw_results = raw_data
            raw_keys = {}
            raw_gap_ends = {}
        server.state.results = {format_timestamp_for_youtube(shared_utils.parse_ts(k)): v for k, v in raw_results.items()}
        server.state.results_keys = {format_timestamp_for_youtube(shared_utils.parse_ts(k)): v for k, v in raw_keys.items()}
        # END marks (start ts -> end ts); older progress files have no key.
        server.state.gap_ends = {
            format_timestamp_for_youtube(shared_utils.parse_ts(k)): format_timestamp_for_youtube(shared_utils.parse_ts(v))
            for k, v in raw_gap_ends.items()
        }

        # Adopt results.txt rows newer than progress.json: review-panel edits
        # commit to results.txt immediately, progress.json only on the next
        # save_state(); a quit before that left the txt ahead, and resuming
        # from progress.json alone reverted those fixes on the next save
        # (the "added song reverts to old song" bug). In-sync files merge
        # as a no-op.
        try:
            merged_count = server.merge_results_txt(progress_file, youtube_out)
            if merged_count:
                logger.info(f"[RESUME] {merged_count} row(s) restored from newer {youtube_out.name}")
        except Exception as e:
            logger.warning(f"[RESUME] results.txt merge failed: {e}")

    # Drop gap ends whose start row no longer exists (orphaned by UNDO/edits).
    server.state.gap_ends = {
        start_ts: end_ts for start_ts, end_ts in server.state.gap_ends.items()
        if start_ts in server.state.results
    }

    # Rebuild manual-review flags from any 🚩 markers already in results.txt
    # (e.g. left over from a previous session)
    try:
        flagged_count = server.rebuild_flags_from_file()
        if flagged_count:
            logger.info(f"[FLAGS] Restored {flagged_count} flagged row(s) from results.txt")
    except Exception as e:
        logger.warning(f"[FLAGS] Could not restore flags: {e}")

    insertion_order = sorted(server.state.results.keys(), key=shared_utils.parse_ts)

    # Blank rows are a committed state (🧹 cleared, or auto-"Unidentified")
    # and keep their meaning after resume. Only a stray None (never produced
    # by any endpoint) re-queues here; the old blanket "" → "Processing..."
    # conversion re-identified rows the user had deliberately cleared.
    for m in server.state.results:
        if server.state.results[m] is None:
            server.state.results[m] = "Processing..."

    # Engine pipeline order: from JRPD_ENGINE_ORDER (panel pref carried via
    # jrpd:// by jrpd_protocol.py) or the built-in default. The panel can
    # still change it live via /set_engine_order; identify_song reads
    # server.state.engine_order fresh for every row.
    from config import ENGINE_ORDER as _CONFIG_ENGINE_ORDER
    server.state.engine_order = list(_CONFIG_ENGINE_ORDER)
    logger.info(f"[START] Engine order: {' -> '.join(server.state.engine_order)}")

    # Start HTTP server in thread
    server.state.main_loop = asyncio.get_running_loop()
    server.state.review_done_event = asyncio.Event()
    MARK_QUEUE = asyncio.Queue()
    server.state.mark_queue = MARK_QUEUE

    threading.Thread(target=start_server, daemon=True).start()

    logger.info(f"[START] Video ID: {runtime.VIDEO_ID}")
    logger.info(f"Files stored in: {video_dir}")
    logger.info(f"Server listening on port {PORT}. YOU CAN START MARKING NOW.")

    shazam = create_shazam_client(language='ja-JP', endpoint_country='JP')
    shazam_en = create_shazam_client(language='en-US', endpoint_country='US')
    audio_path = ensure_audio(runtime.VIDEO_ID, video_dir)
    if not audio_path:
        logger.error("Failed to download/locate audio file. Exiting.")
        return
    server.state.audio_path = str(audio_path)
    server.state.snippets_dir = str(snippets_dir)

    bili_session = is_bilibili_video_id(runtime.VIDEO_ID)
    bili_meta = None
    bili_meta_fetched = False

    def get_bili_meta():
        """Fetch the source metadata once; cache failures for this session."""
        nonlocal bili_meta, bili_meta_fetched
        if not bili_session:
            return None
        if not bili_meta_fetched:
            bili_meta_fetched = True
            bili_meta = get_bilibili_video_meta(runtime.VIDEO_ID)
            if not bili_meta:
                logger.warning("[BILI] Metadata unavailable; derived results skipped")
        return bili_meta

    def finalize_results_file():
        """Last flush: raw results.txt plus the derived Bilibili file."""
        save_state()
        if bili_session:
            meta = get_bili_meta()
            if meta:
                result = server.refresh_bilibili_results(meta)
                if result["ok"]:
                    logger.info(f"[BILI] Derived results written to {result['path']}")
                else:
                    logger.warning(f"[BILI] Derived results skipped: {result['msg']}")

    def save_state():
        """Save current progress to disk (raw results.txt only)."""
        try:
            # progress.json goes through server.save_progress_file() — the same
            # atomic, locked path the review-panel endpoints use — so every
            # exit point (Ctrl+C, panel Quit, Done) leaves the pair in sync.
            server.save_progress_file()
            out_lines = []
            for m in sorted(server.state.results.keys(), key=shared_utils.parse_ts):
                # Values are stored/displayed verbatim — no CV stripping or
                # artist-name normalization.
                val = server.state.results[m]
                if val == "Unidentified":
                    val = ""
                # Preserve manual-review flags as a trailing marker
                if m in server.state.flagged_ts:
                    val = f"{val} 🚩" if val else "🚩"
                out_lines.append(f"{m} {val}\n")
            with server._STATE_FILES_LOCK:
                with youtube_out.open("w", encoding="utf-8", newline='') as f:
                    f.writelines(out_lines)
            if bili_session:
                meta = get_bili_meta()
                if meta:
                    result = server.refresh_bilibili_results(meta)
                    if not result["ok"]:
                        logger.warning(f"[BILI] Derived results skipped: {result['msg']}")
        except OSError as e:
            logger.error(f"Error saving state: {e}")
        except Exception as e:
            logger.error(f"Unexpected error saving state: {e}")

    async def queue_worker():
        """Process mark queue."""
        while True:
            ts = await MARK_QUEUE.get()
            try:
                if ts == "[FINISH]":
                    server.state.is_finished = True
                    continue
                if ts.startswith("[END]"):
                    # END closes the most recently inserted mark's segment.
                    # The queue is FIFO, so insertion_order[-1] is still the
                    # start the client paired with (same derivation as UNDO).
                    try:
                        end_sec = float(ts[len("[END]"):])
                    except (ValueError, TypeError):
                        logger.warning(f"[END] Unparseable end token: {ts!r}")
                        continue
                    if not insertion_order:
                        logger.warning("[END] Requested but no start mark to close.")
                        continue
                    start_ts = insertion_order[-1]
                    start_sec = shared_utils.parse_ts(start_ts)
                    if end_sec <= start_sec:
                        logger.warning(f"[END] End {end_sec:.1f}s not after start {start_ts} ({start_sec:.1f}s); ignored.")
                        continue
                    end_ts = format_timestamp_for_youtube(end_sec)
                    server.state.gap_ends[start_ts] = end_ts
                    # Any gap recorded before this END is stale.
                    server.state.row_gaps.pop(start_ts, None)
                    logger.info(f"[END] Gap for {start_ts} ends {end_ts} ({end_sec - start_sec:.1f}s)")
                    save_state()
                    continue
                if ts == "[UNDO]":
                    if insertion_order:
                        last_added = insertion_order.pop()
                        logger.info(f"[UNDO] Removed: {last_added}")
                        if last_added in server.state.results:
                            del server.state.results[last_added]
                        server.state.results_keys.pop(last_added, None)
                        server.state.gap_ends.pop(last_added, None)
                        server.state.row_gaps.pop(last_added, None)
                    else:
                        logger.warning("[UNDO] Requested but no markers to remove.")
                    save_state()
                    continue
                ts_formatted = format_timestamp_for_youtube(ts)
                logger.info(f"[MARKER] Received: {ts_formatted}")
                if ts_formatted not in server.state.results:
                    server.state.results[ts_formatted] = "Processing..."
                    insertion_order.append(ts_formatted)
                save_state()
            except Exception as e:
                logger.error(f"Error processing mark: {e}")
            finally:
                MARK_QUEUE.task_done()

    worker_task = asyncio.create_task(queue_worker())

    # Cache video duration once at the start of the main loop (avoid redundant ffprobe calls)
    video_duration = 0
    try:
        probe_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)]
        video_duration = float(subprocess.check_output(probe_cmd).decode('utf-8').strip())
        logger.debug(f"[INIT] Cached video duration: {video_duration:.1f}s")
    except subprocess.CalledProcessError as e:
        logger.warning(f"Failed to get video duration: {e}")
    except Exception as e:
        logger.warning(f"Unexpected error getting duration: {e}")
    server.state.video_duration = video_duration

    while True:
        if server.state.quit_requested:
            logger.info("[QUIT] Session quit via review panel. Audio deleted; txt/json kept. Exiting.")
            finalize_results_file()
            worker_task.cancel()
            break
        sorted_keys = sorted(server.state.results.keys(), key=shared_utils.parse_ts)
        target = None
        for i, m in enumerate(sorted_keys):
            if server.state.results[m] == "Processing...":
                # A recorded END closes the segment, so it need not wait for
                # two more marks (or FINISH) like an un-ended row does.
                if i + 2 < len(sorted_keys) or server.state.is_finished or m in server.state.gap_ends:
                    target = m
                    break

        if target:
            if not server.try_acquire_ident_slot():
                # A re-identify job owns the engines right now. Leave the
                # row Processing... and retry on the next loop tick.
                await asyncio.sleep(1)
                continue
            try:
                idx = sorted_keys.index(target)
                current_sec = shared_utils.parse_ts(target)

                gap = (shared_utils.parse_ts(sorted_keys[idx + 1]) - current_sec) if idx + 1 < len(sorted_keys) else (video_duration - current_sec if video_duration > current_sec else 120.0)
                # A recorded END trims the segment to its real end.
                end_ts = server.state.gap_ends.get(target)
                if end_ts:
                    end_gap = shared_utils.parse_ts(end_ts) - current_sec
                    if end_gap > 0:
                        gap = end_gap
                server.state.row_gaps[target] = gap
                logger.info(f"[TARGET] {target} (Gap: {gap:.1f}s)")

                def _cache_auto_engine(engine, raw_hits, song=None, window=None, disabled=False, blocked=None):
                    """Remember each engine phase the auto pass actually ran."""
                    server.record_auto_ident_result(
                        target, gap, engine, raw_hits, song=song, window=window,
                        disabled=disabled, blocked=blocked,
                    )

                found_name = await identify_song(
                    shazam, shazam_en, audio_path, current_sec, gap, snippets_dir,
                    (idx + 1 == len(sorted_keys)), target,
                    on_engine_result=_cache_auto_engine,
                    engine_order=list(server.state.engine_order),
                )
                if target in server.state.results:
                    display_name = str(found_name) if found_name else "Unidentified"
                    server.state.results[target] = display_name
                    if display_name != "Unidentified":
                        # Bind the row to the key resolution actually used. The
                        # resolver hands it back with the display text, so the
                        # binding never depends on re-parsing the display (which
                        # cannot disambiguate two songs sharing a title).
                        resolved_key = getattr(found_name, "key", None)
                        if resolved_key:
                            server._note_row_key(target, key=resolved_key)
                        else:
                            server._note_row_key(target, display=display_name)
                    save_state()
            finally:
                server.release_ident_slot()
        elif server.state.is_finished and not any(res == "Processing..." for res in server.state.results.values()):
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass

            logger.info("=" * 60)
            logger.info(" SESSION COMPLETE - ENTERING REVIEW MODE")
            logger.info("=" * 60)
            logger.info("[REVIEW] Results panel active in browser. Server staying alive.")
            logger.info("[REVIEW] Press Ctrl+C or click Done/Copy in panel to exit.")
            server.state.is_session_done = True

            try:
                await server.state.review_done_event.wait()
            finally:
                # Always release the shared ACRCloud ClientSession, otherwise
                # asyncio prints "Unclosed client session / Unclosed connector"
                # on exit (close_acr_session() was defined but never called).
                try:
                    from acrcloud import close_acr_session
                    await close_acr_session()
                except Exception as e:
                    logger.warning(f"Error closing ACR session: {e}")
            # Flush on every review-mode exit (Done / Copy / Quit): panel edits
            # commit to progress.json immediately now, but this guarantees the
            # final on-disk pair always matches the last panel state.
            finalize_results_file()
            kind = server.state.review_done_kind
            if kind == "quit":
                logger.info("[QUIT] Session quit via review panel. Audio deleted; txt/json kept. Exiting.")
            elif kind == "close":
                logger.info("[REVIEW] Review closed via Copy button. Exiting.")
            else:
                logger.info("[REVIEW] Review done. Exiting.")
            # Both Done (/review_done, kind="done") and Copy in review mode
            # (/close_review, kind="close") finish the session, so the audio
            # file must be deleted for either — not just "done".
            # kind="quit" skips this: /quit_session already deleted the audio
            # (plus partials and snippets) before the event was set.
            if server.state.is_finished and kind in ("done", "close"):
                if audio_path and audio_path.exists():
                    try:
                        audio_path.unlink()
                        logger.info(f"[CLEANUP] Deleted audio file: {audio_path.name}")
                    except OSError as e:
                        logger.warning(f"Could not delete audio file: {e}")
                    except Exception as e:
                        logger.warning(f"Unexpected error deleting audio: {e}")
            break
        else:
            await asyncio.sleep(1)

    # Panel Quit: end the process immediately instead of waiting for
    # asyncio/daemon teardown, so the console quits right away.
    if server.state.quit_requested:
        logger.info("[QUIT] Process terminated by panel Quit button.")
        os._exit(0)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # Best-effort final commit: panel edits persist via save_progress_file()
        # on every state change, but write the very last in-memory state so
        # Ctrl+C timing can't drop an edit. Atomic write, never blocks long.
        try:
            server.save_progress_file()
        except Exception:
            pass
        logger.info("Interrupted by user. Exiting.")
    except Exception as e:
        logger.critical(f"Fatal error: {e}")
        raise
