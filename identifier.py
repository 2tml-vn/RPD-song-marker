"""
Song identification logic for JRPD marker system.
Pipeline: Shazam -> SongFinder -> AHA Music -> ACRCloud.
"""
import asyncio
import subprocess
import time
import logging
from pathlib import Path
from typing import Optional

import acrcloud
import aha_api
import songfinder_api
from config import ACR_CONFIG, AHA_CONFIG, SONGFINDER_CONFIG
from song_resolver import resolve_song_name
import shared_utils

logger = logging.getLogger("JRPD")


class IdentificationError(Exception):
    """Custom exception for song identification errors."""
    pass


class ShazamIdentificationError(IdentificationError):
    """Exception for Shazam-specific identification errors."""
    pass


class ACRCloudIdentificationError(IdentificationError):
    """Exception for ACRCloud-specific identification errors."""
    pass


async def _extract_audio_segment(
    audio_path: Path,
    current_sec: float,
    offset: float,
    duration: float,
    output_path: Path
) -> bool:
    """
    Extract an audio segment using ffmpeg.

    Args:
        audio_path: Path to source audio file
        current_sec: Start position in seconds
        offset: Offset from current_sec
        duration: Duration of segment
        output_path: Path for output file

    Returns:
        True if successful, False otherwise
    """
    cmd = [
        "ffmpeg", "-y",
        "-ss", str(current_sec + offset),
        "-t", str(duration),
        "-i", str(audio_path),
        "-vn",
        "-loglevel", "error",
        str(output_path)
    ]

    try:
        result = subprocess.run(cmd, timeout=60, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error(f"[FFMPEG] Error extracting segment: {result.stderr[:200] if result.stderr else 'unknown error'}")
            return False
        return True
    except subprocess.TimeoutExpired:
        logger.error(f"[FFMPEG] Timeout extracting segment at {current_sec + offset}s")
        return False
    except FileNotFoundError:
        logger.error("[FFMPEG] ffmpeg not found in PATH")
        return False
    except Exception as e:
        logger.error(f"[FFMPEG] Unexpected error: {e}")
        return False


async def _recognize_shazam_snippet(
    shazam,
    shazam_en,
    snippet_path: Path,
    collect_raw: Optional[list] = None,
) -> Optional[str]:
    """
    Recognize an already-extracted audio snippet with Shazam.

    Same resolve/discard contract as :func:`_identify_with_shazam` but
    takes a ready file instead of extracting a window. Raw hits are
    appended to ``collect_raw`` (even when DB resolve fails/discards)
    as ``{"title", "artist", "track_id", "detail", "candidates"}`` so
    re-identify callers can surface all engines side-by-side.

    Returns:
        Resolved display name, "Unidentified" for wrong-matches, or
        None when there is no recognition / the hit was discarded.
    """
    if not snippet_path.exists():
        logger.error(f" [Shazam] Extracted file does not exist: {snippet_path}")
        return None

    file_size = snippet_path.stat().st_size
    if file_size == 0:
        logger.error(f" [Shazam] Extracted file is empty: {snippet_path}")
        return None

    if file_size < 1000:
        logger.warning(" [Shazam] Extracted file is very small (%d bytes): %s", file_size, snippet_path)
    else:
        logger.debug(" [Shazam] Extracted file size: %d bytes", file_size)

    try:
        # Recognize with Shazam (let shazamio handle retries via aiohttp_retry)
        out = await shazam.recognize(str(snippet_path))

        if out and 'track' in out:
            track = out['track']
            logger.info(" [RAW SHAZAM] %s - %s (track_id=%s)", track['title'], track['subtitle'], track.get('key'))

            title = track.get('title', '')
            artist = track.get('subtitle', '')
            track_id = track.get('key')
            if collect_raw is not None:
                try:
                    collect_raw.append({
                        'title': title,
                        'artist': artist,
                        'track_id': track_id,
                        'detail': {'title': title, 'artist': artist, 'track_id': track_id},
                        'candidates': [{'title': title, 'artist': artist, 'track_id': track_id}],
                    })
                except Exception:
                    pass

            title_clean = shared_utils.clean_title(title)

            logger.debug(" [SHAZAM] Calling resolve_song_name with title_clean='%s' artist='%s' track_id=%s", title_clean, artist, track_id)
            full_match_name = await resolve_song_name(title_clean, artist, track_id, shazam_en)

            # Check for discard (None return)
            if full_match_name is None:
                logger.info(" [DISCARDED - SHAZAM] '%s' marked as discard, continuing...", title_clean)
                return None

            logger.info(" [MATCH - SHAZAM] %s", full_match_name)
            return full_match_name
        else:
            logger.debug(" [SHAZAM] No track in response")
            return None

    except KeyError as e:
        logger.debug(" [Shazam] Missing key in response: %s", e)
        return None
    except Exception as e:
        error_type = type(e).__name__
        error_str = str(e)

        # Enhanced diagnostic logging
        if "semaphore timeout" in error_str.lower():
            logger.error(f" [Shazam] NETWORK ERROR: Connection timeout to Shazam servers")
            logger.error(f" [Shazam] DIAGNOSIS: Possible causes:")
            logger.error(f" [Shazam]   1. Internet connectivity issue (check network/firewall)")
            logger.error(f" [Shazam]   2. Shazam server is down or overloaded")
            logger.error(f" [Shazam]   3. DNS resolution failure for amp.shazam.com")
            logger.error(f" [Shazam]   4. VPN/Proxy blocking the connection")
        elif "name or service not known" in error_str.lower() or "getaddrinfo" in error_str.lower():
            logger.error(f" [Shazam] DNS ERROR: Cannot resolve amp.shazam.com")
        elif "connection refused" in error_str.lower():
            logger.error(f" [Shazam] CONNECTION REFUSED: Shazam server rejected the connection")
        elif "timeout" in error_str.lower():
            logger.error(f" [Shazam] TIMEOUT: Request took too long to complete")
        else:
            logger.error(f" [Shazam] Error type: {error_type}")

        logger.error(f" [Shazam] Error: {e}")
        return None


async def _recognize_songfinder_snippet(
    shazam_en,
    snippet_path: Path,
    collect_raw: Optional[list] = None,
    stop_event=None,
) -> Optional[str]:
    """Recognize an already-extracted snippet with SongFinder (after Shazam)."""
    try:
        result = await songfinder_api.recognize(str(snippet_path), stop_event=stop_event)
        if result:
            if collect_raw is not None:
                try:
                    collect_raw.append(result)
                except Exception:
                    pass
            logger.info(
                " [RAW SONGFINDER] %s - %s (best guess)",
                result['title'], result['artist'],
            )
            title_clean = shared_utils.clean_title(result['title'])
            match = await resolve_song_name(
                title_clean, result['artist'], None, shazam_en,
                en_hint=result.get('en_title'),
            )
            if match is None:
                logger.info(" [DISCARDED - SONGFINDER] '%s' marked as discard", title_clean)
                return None
            logger.info(" [MATCH - SONGFINDER] %s", match)
            return match
        logger.debug(" [SONGFINDER] No result from recognition")
        return None
    except songfinder_api.SongFinderCancelledError:
        logger.debug(" [SONGFINDER] Recognition cancelled by caller")
        return None
    except songfinder_api.SongFinderRateLimitedError:
        raise
    except KeyError as e:
        logger.debug(" [SONGFINDER] Missing key in response: %s", e)
    except Exception as e:
        logger.warning(f" [SONGFINDER] Error: {e}")
    return None


async def _recognize_aha_snippet(
    shazam_en,
    snippet_path: Path,
    collect_raw: Optional[list] = None,
    stop_event=None,
) -> Optional[str]:
    """
    Recognize an already-extracted audio snippet with AHA Music.

    Same contract as :func:`_identify_with_aha` but takes a ready
    file instead of extracting a window. ``stop_event`` aborts the retry
    ladder when a re-identify job is cancelled.
    """
    try:
        aha_result = await aha_api.recognize(str(snippet_path), stop_event=stop_event)

        if aha_result:
            if collect_raw is not None:
                try:
                    collect_raw.append(aha_result)
                except Exception:
                    pass
            logger.info(
                " [RAW AHA] %s - %s (en: %s)",
                aha_result['title'], aha_result['artist'], aha_result.get('en_title'),
            )

            title_clean = shared_utils.clean_title(aha_result['title'])
            artist = aha_result['artist']
            en_hint = aha_result.get('en_title')

            logger.debug(" [AHA] Calling resolve_song_name with title_clean='%s' artist='%s' en_hint=%s", title_clean, artist, en_hint)
            aha_match = await resolve_song_name(title_clean, artist, None, shazam_en, en_hint=en_hint)

            # Check for discard (None return)
            if aha_match is None:
                logger.info(" [DISCARDED - AHA] '%s' marked as discard, continuing...", title_clean)
                return None

            logger.info(" [MATCH - AHA] %s", aha_match)
            return aha_match
        else:
            logger.debug(" [AHA] No result from recognition")
            return None
    except aha_api.AhaCancelledError:
        logger.debug(" [AHA] Recognition cancelled by caller")
        return None
    except aha_api.AhaRateLimitedError:
        # Endpoint answers 429 to everything now. Re-raise so the calling
        # sweep can stop re-firing AHA windows and surface a real
        # "rate-limited" status — NOT a misleading silent "no match".
        raise
    except KeyError as e:
        logger.debug(" [AHA] Missing key in response: %s", e)
    except Exception as e:
        error_type = type(e).__name__
        error_str = str(e)

        # Diagnose the specific error
        if "semaphore timeout" in error_str.lower():
            logger.error(f" [AHA] NETWORK ERROR: Connection timeout")
            logger.error(f" [AHA] DIAGNOSIS: Possible causes:")
            logger.error(f" [AHA]   1. Internet connectivity issue")
            logger.error(f" [AHA]   2. AHA Music server is down or overloaded")
        elif "name or service not known" in error_str.lower() or "getaddrinfo" in error_str.lower():
            logger.error(f" [AHA] DNS ERROR: Cannot resolve aha-music.com")
        elif "connection refused" in error_str.lower():
            logger.error(f" [AHA] CONNECTION REFUSED")
        elif "timeout" in error_str.lower():
            logger.error(f" [AHA] TIMEOUT: Request took too long")
        else:
            logger.error(f" [AHA] Error type: {error_type}")

        logger.error(f" [AHA] Error: {e}")

    return None


async def _recognize_acrcloud_snippet(
    shazam_en,
    snippet_path: Path,
    collect_raw: Optional[list] = None,
) -> Optional[str]:
    """
    Recognize an already-extracted audio snippet with ACRCloud.

    Same contract as :func:`_identify_with_acrcloud` but takes a
    ready file instead of extracting a window.
    """
    try:
        acr_result = await acrcloud.recognize(
            str(snippet_path),
            access_key=ACR_CONFIG['access_key'],
            access_secret=ACR_CONFIG['access_secret'],
            host=ACR_CONFIG['host']
        )

        if acr_result:
            if collect_raw is not None:
                try:
                    collect_raw.append(acr_result)
                except Exception:
                    pass
            logger.info(
                " [RAW ACRCLOUD] %s - %s (en: %s)",
                acr_result['title'], acr_result['artist'], acr_result.get('en_title'),
            )

            title_clean = shared_utils.clean_title(acr_result['title'])
            artist = acr_result['artist']
            en_hint = acr_result.get('en_title')

            logger.debug(" [ACRCloud] Calling resolve_song_name with title_clean='%s' artist='%s' en_hint=%s", title_clean, artist, en_hint)
            acr_match = await resolve_song_name(title_clean, artist, None, shazam_en, en_hint=en_hint)

            # Check for discard (None return)
            if acr_match is None:
                logger.info(" [DISCARDED - ACRCLOUD] '%s' marked as discard, continuing...", title_clean)
                return None

            logger.info(" [MATCH - ACRCLOUD] %s", acr_match)
            return acr_match
        else:
            logger.debug(" [ACRCloud] No result from recognition")
            return None
    except acrcloud.AcrQuotaExceededError:
        # Account hit its request limit. Re-raise so the calling sweep
        # can stop re-firing ACR windows and surface a real
        # "quota exceeded" status — NOT a misleading silent "no match".
        raise
    except KeyError as e:
        logger.debug(" [ACRCloud] Missing key in response: %s", e)
    except Exception as e:
        error_type = type(e).__name__
        error_str = str(e)

        # Diagnose the specific error
        if "semaphore timeout" in error_str.lower():
            logger.error(f" [ACRCloud] NETWORK ERROR: Connection timeout")
            logger.error(f" [ACRCloud] DIAGNOSIS: Possible causes:")
            logger.error(f" [ACRCloud]   1. Internet connectivity issue")
            logger.error(f" [ACRCloud]   2. ACRCloud server is down or overloaded")
        elif "name or service not known" in error_str.lower() or "getaddrinfo" in error_str.lower():
            logger.error(f" [ACRCloud] DNS ERROR: Cannot resolve ACRCloud host")
        elif "connection refused" in error_str.lower():
            logger.error(f" [ACRCloud] CONNECTION REFUSED")
        elif "timeout" in error_str.lower():
            logger.error(f" [ACRCloud] TIMEOUT: Request took too long")
        else:
            logger.error(f" [ACRCloud] Error type: {error_type}")

        logger.error(f" [ACRCloud] Error: {e}")

    return None


async def _identify_with_shazam(
    shazam,
    shazam_en,
    temp_name: Path,
    current_sec: float,
    offset: float,
    audio_path: Path,
    sliding_windows: list,
    i: int,
    collect_raw: Optional[list] = None,
) -> Optional[str]:
    """
    Attempt song identification using Shazam.

    Args:
        collect_raw: optional list that each raw Shazam hit is appended
            to (even when DB resolve fails/discards), so the re-identify
            job can surface all engines side-by-side.

    Returns:
        Song name if identified, None otherwise
    """
    # Extract audio segment
    if not await _extract_audio_segment(
        audio_path, current_sec, offset, sliding_windows[i][1], temp_name
    ):
        return None

    return await _recognize_shazam_snippet(shazam, shazam_en, temp_name, collect_raw=collect_raw)


async def _identify_with_acrcloud(
    shazam_en,
    temp_name: Path,
    current_sec: float,
    offset: float,
    audio_path: Path,
    sliding_windows: list,
    i: int,
    collect_raw: Optional[list] = None,
) -> Optional[str]:
    """
    Attempt song identification using ACRCloud.

    Args:
        collect_raw: optional list that each raw acr_result dict is appended
            to (even when DB resolve fails/discards), so the re-identify
            job can surface full ACRCloud details.

    Returns:
        Song name if identified, None otherwise
    """
    # Extract audio segment
    if not await _extract_audio_segment(
        audio_path, current_sec, offset, sliding_windows[i][1], temp_name
    ):
        return None

    return await _recognize_acrcloud_snippet(shazam_en, temp_name, collect_raw=collect_raw)


async def _identify_with_aha(
    shazam_en,
    temp_name: Path,
    current_sec: float,
    offset: float,
    audio_path: Path,
    sliding_windows: list,
    i: int,
    collect_raw: Optional[list] = None,
) -> Optional[str]:
    """
    Attempt song identification using AHA Music (public ACRCloud-DB proxy).

    Same contract as :func:`_identify_with_acrcloud`.

    Args:
        collect_raw: optional list that each raw aha_result dict is appended
            to (even when DB resolve fails/discards), so the re-identify
            job can surface full details.

    Returns:
        Song name if identified, None otherwise
    """
    # Extract audio segment
    if not await _extract_audio_segment(
        audio_path, current_sec, offset, sliding_windows[i][1], temp_name
    ):
        return None

    return await _recognize_aha_snippet(shazam_en, temp_name, collect_raw=collect_raw)


async def _identify_with_songfinder(
    shazam_en,
    temp_name: Path,
    current_sec: float,
    offset: float,
    audio_path: Path,
    sliding_windows: list,
    i: int,
    collect_raw: Optional[list] = None,
    stop_event=None,
) -> Optional[str]:
    """Attempt identification with SongFinder (pipeline step after Shazam)."""
    if not await _extract_audio_segment(
        audio_path, current_sec, offset, sliding_windows[i][1], temp_name
    ):
        return None
    return await _recognize_songfinder_snippet(
        shazam_en, temp_name, collect_raw=collect_raw, stop_event=stop_event
    )


async def identify_song(
    shazam,
    shazam_en,
    audio_path: Path,
    current_sec: float,
    gap: float,
    snippets_dir: Path,
    is_last_segment: bool = False,
    target: str = "",
    on_engine_result=None,
) -> str:
    """
    Identify a song from an audio segment. Pipeline order:
    Shazam -> SongFinder -> AHA Music -> ACRCloud, stopping at first match.

    Args:
        shazam: Shazam client instance
        shazam_en: Shazam EN client for international names
        audio_path: Path to the source audio file
        current_sec: Current position in seconds
        gap: Duration of the unidentified segment
        snippets_dir: Directory for temporary audio snippets
        is_last_segment: Whether this is the last segment
        target: Target timestamp string for logging purposes
        on_engine_result: Optional callback invoked once per engine phase that
            actually ran, as on_engine_result(engine, raw_hits, song=...,
            window=..., disabled=..., blocked=...). Used to cache the answers
            for later re-identification. Engines skipped by an earlier match
            are never reported, so their cache slots stay empty.

    Returns:
        The formatted display name string or "Unidentified"
    """
    def _report(engine, raw_hits, song=None, window=None, disabled=False, blocked=None):
        if on_engine_result is None:
            return
        try:
            on_engine_result(
                engine, list(raw_hits or []), song=song, window=window,
                disabled=disabled, blocked=blocked,
            )
        except Exception as e:
            logger.warning("[IDENTIFY] engine-result callback failed: %s", e)

    try:
        sliding_windows = shared_utils.get_optimal_sliding_windows(gap)
    except Exception as e:
        logger.error(f"Error calculating sliding windows: {e}")
        return "Unidentified"

    logger.debug("[IDENTIFY] Sliding windows: %s", sliding_windows)

    # Phase 1: Shazam Identification
    logger.info("[IDENTIFY] Phase 1: Shazam Identification")

    shazam_raw: list = []
    for i, (offset, d) in enumerate(sliding_windows):
        logger.info(" [Shazam] Window %d/%d: extract @ %.1fs (offset +%.1fs, dur %.1fs)", i+1, len(sliding_windows), current_sec + offset, offset, d)

        temp_name = snippets_dir / f"seg_{int(time.time())}_shazam.wav"
        try:
            result = await _identify_with_shazam(
                shazam, shazam_en, temp_name, current_sec, offset, audio_path,
                sliding_windows, i, collect_raw=shazam_raw,
            )
            if result:
                logger.info(" [Shazam] SUCCESS on window %d: %s", i+1, result)
                _report("shazam", shazam_raw, song=result, window=i + 1)
                return result
            else:
                logger.debug(" [Shazam] No match on window %d", i+1)
        finally:
            # Cleanup temp file
            if temp_name.exists():
                try:
                    temp_name.unlink()
                except OSError as e:
                    logger.warning("Could not remove temp file %s: %s", temp_name, e)

    # Shazam ran every window without a DB match — cache that definitive
    # "no match" (including any raw hints) so re-identify won't re-ask it.
    _report("shazam", shazam_raw)

    # Phase 2: SongFinder (free metasearch), directly after Shazam
    sf_raw: list = []
    sf_blocked = None
    if songfinder_api.rate_limited():
        logger.warning("[IDENTIFY] Phase 2 (SongFinder) skipped — rate-limited earlier this process")
        _report("songfinder", sf_raw, blocked="cooldown")
    elif SONGFINDER_CONFIG.get('enabled', True):
        logger.info("[IDENTIFY] Phase 2: SongFinder")
        for i, (offset, d) in enumerate(sliding_windows):
            logger.info(" [SONGFINDER] Window %d/%d: extract @ %.1fs (offset +%.1fs, dur %.1fs)", i+1, len(sliding_windows), current_sec + offset, offset, d)
            temp_name = snippets_dir / f"seg_{int(time.time())}_songfinder.wav"
            try:
                try:
                    result = await _identify_with_songfinder(
                        shazam_en, temp_name, current_sec, offset, audio_path,
                        sliding_windows, i, collect_raw=sf_raw,
                    )
                except songfinder_api.SongFinderRateLimitedError as e:
                    songfinder_api.mark_rate_limited()
                    sf_blocked = "rate_limited"
                    logger.warning(
                        "[IDENTIFY] SongFinder rate-limited (x%d) — skipping remaining %d window(s) this pass, falling to AHA",
                        e.attempts, len(sliding_windows) - i - 1,
                    )
                    break
                if result:
                    logger.info(" [SONGFINDER] SUCCESS on window %d: %s", i+1, result)
                    _report("songfinder", sf_raw, song=result, window=i + 1)
                    return result
                logger.debug(" [SONGFINDER] No match on window %d", i+1)
            finally:
                if temp_name.exists():
                    try:
                        temp_name.unlink()
                    except OSError as e:
                        logger.warning("Could not remove temp file %s: %s", temp_name, e)
        _report("songfinder", sf_raw, blocked=sf_blocked)
    else:
        logger.debug("[IDENTIFY] Phase 2 (SongFinder) disabled via config, skipping")
        _report("songfinder", [], disabled=True)

    # Phase 3: AHA Music Fallback (public ACRCloud-DB proxy, no credentials)
    aha_raw: list = []
    aha_blocked = None
    if aha_api.rate_limited():
        # A full 429 ladder was already confirmed this process. Skip the
        # whole phase without a single HTTP request; report "cooldown" so
        # the cache slot is filled (no re-ask) without a duplicate toast.
        logger.warning("[IDENTIFY] Phase 3 (AHA) skipped — rate-limited earlier this process")
        _report("aha", aha_raw, blocked="cooldown")
    elif AHA_CONFIG.get('enabled', True):
        logger.info("[IDENTIFY] Phase 3: AHA Music Fallback")

        for i, (offset, d) in enumerate(sliding_windows):
            logger.info(" [AHA] Window %d/%d: extract @ %.1fs (offset +%.1fs, dur %.1fs)", i+1, len(sliding_windows), current_sec + offset, offset, d)

            temp_name = snippets_dir / f"seg_{int(time.time())}_aha.wav"
            try:
                try:
                    result = await _identify_with_aha(
                        shazam_en, temp_name, current_sec, offset, audio_path,
                        sliding_windows, i, collect_raw=aha_raw,
                    )
                except aha_api.AhaRateLimitedError as e:
                    # Endpoint is 429-ing everything. Record the process-wide
                    # cooldown, report and stop re-firing AHA for the remaining
                    # windows of this pass. Only a fresh scan re-enables AHA.
                    aha_api.mark_rate_limited()
                    aha_blocked = "rate_limited"
                    logger.warning(
                        "[IDENTIFY] AHA rate-limited (HTTP 429 x%d) — skipping remaining %d AHA window(s) this pass, falling to ACRCloud",
                        e.attempts, len(sliding_windows) - i - 1,
                    )
                    break
                if result:
                    logger.info(" [AHA] SUCCESS on window %d: %s", i+1, result)
                    _report("aha", aha_raw, song=result, window=i + 1)
                    return result
                else:
                    logger.debug(" [AHA] No match on window %d", i+1)
            finally:
                # Cleanup temp file
                if temp_name.exists():
                    try:
                        temp_name.unlink()
                    except OSError as e:
                        logger.warning("Could not remove temp file %s: %s", temp_name, e)
        _report("aha", aha_raw, blocked=aha_blocked)
    else:
        logger.debug("[IDENTIFY] Phase 3 (AHA) disabled via config, skipping")
        _report("aha", [], disabled=True)

    # Phase 4: ACRCloud Fallback
    logger.info("[IDENTIFY] Phase 4: ACRCloud Fallback")

    acr_raw: list = []
    acr_blocked = None
    if acrcloud.quota_exhausted():
        # A previous ACR call this process already confirmed the account
        # limit (code 3003). Skip the whole phase without new requests.
        logger.warning("[IDENTIFY] ACRCloud quota already exhausted (3003) this run — skipping ACR fallback phase")
        _report("acrcloud", acr_raw, blocked="quota_exceeded")
        logger.info(" [FINAL RESULT] Unidentified")
        return "Unidentified"

    for i, (offset, d) in enumerate(sliding_windows):
        logger.info(" [ACRCloud] Window %d/%d: extract @ %.1fs (offset +%.1fs, dur %.1fs)", i+1, len(sliding_windows), current_sec + offset, offset, d)

        temp_name = snippets_dir / f"seg_{int(time.time())}_acr.wav"
        try:
            try:
                result = await _identify_with_acrcloud(
                    shazam_en, temp_name, current_sec, offset, audio_path,
                    sliding_windows, i, collect_raw=acr_raw,
                )
            except acrcloud.AcrQuotaExceededError as e:
                # Account limit confirmed live: stop re-firing ACR for
                # the remaining windows of THIS pass; the module-level
                # flag now also blocks every later call this process.
                acrcloud._quota_exhausted = True
                acr_blocked = "quota_exceeded"
                logger.warning(
                    "[IDENTIFY] ACRCloud quota exceeded (code %s) — skipping remaining %d ACR window(s) this pass",
                    e.code, len(sliding_windows) - i - 1,
                )
                break
            if result:
                logger.info(" [ACRCloud] SUCCESS on window %d: %s", i+1, result)
                _report("acrcloud", acr_raw, song=result, window=i + 1)
                return result
            else:
                logger.debug(" [ACRCloud] No match on window %d", i+1)
        finally:
            # Cleanup temp file
            if temp_name.exists():
                try:
                    temp_name.unlink()
                except OSError as e:
                    logger.warning("Could not remove temp file %s: %s", temp_name, e)

    _report("acrcloud", acr_raw, blocked=acr_blocked)
    logger.info(" [FINAL RESULT] Unidentified")
    return "Unidentified"
