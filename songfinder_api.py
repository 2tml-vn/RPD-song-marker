"""SongFinder engine adapter for the JRPD identification pipeline.

Wraps the free ``songfinderdev`` recognition API with the production layers
that raw ``identify_file`` leaves to the caller:

- ffmpeg transcode to a small mono .mp3 clip (avoids the 10MB cap and MIME
  guessing from a file extension the library may not know);
- sha256 content cache (positive *and* negative answers);
- retries only for transient failures (network/DNS, 429, 5xx), never for
  permanent 4xx like 400/413/415;
- a process-wide 5s cooldown between calls (10s after a 429), so the auto
  pass and re-identify jobs never trip the per-IP rate limit together.

``recognize()`` conforms to the same contract as acrcloud.py / aha_api.py so
callers can treat all engines interchangeably.
"""
import asyncio
import hashlib
import logging
import os
import random
import subprocess
import tempfile
import threading
import time
from typing import Any, Dict, Optional

from songfinderdev import SongFinder, SongFinderError

from config import SONGFINDER_CONFIG

logger = logging.getLogger("JRPD")


class SongFinderRateLimitedError(Exception):
    """SongFinder answered HTTP 429 on every retry attempt.

    Propagated so a sweep can stop asking this engine and show a real
    "rate-limited" status instead of a misleading silent "no match".
    """

    def __init__(self, attempts: int) -> None:
        self.attempts = attempts
        super().__init__(f"SongFinder rate-limited after {attempts} attempts")


class SongFinderCancelledError(Exception):
    """A caller-supplied stop event aborted a retry ladder."""


# Stateless client, safe to share across loops/threads. Explicit timeout so a
# wedged connection can't hang a whole identification sweep.
_sf = SongFinder(timeout=float(SONGFINDER_CONFIG.get('timeout', 45.0)))

# Session-only recognition cache: sha256(transcoded bytes) -> raw record.
# Negative results (matched=False) are cached too, so a no-match clip never
# spends another request / cooldown slot.
_cache: Dict[str, Dict[str, Any]] = {}
_cache_lock = threading.Lock()

# Process-wide call throttle. The API allows roughly one call every 1-5s;
# we take the conservative end (5s) and raise to 10s after a 429.
_call_lock = threading.Lock()
_last_call = 0.0
_base_interval = max(0.0, float(SONGFINDER_CONFIG.get('min_interval', 5.0)))
_interval = _base_interval

# Process-wide stop-flag, same pattern as acrcloud.py / aha_api.py.
_rate_limited = False


def rate_limited() -> bool:
    """True once a full 429 ladder was confirmed this process."""
    return _rate_limited


def mark_rate_limited() -> None:
    global _rate_limited
    _rate_limited = True


def clear_rate_limit() -> None:
    """Explicitly re-enable SongFinder (fresh scan / test isolation)."""
    global _rate_limited, _interval
    _rate_limited = False
    _interval = _base_interval


def _wait_for_slot() -> None:
    """Block until this process may send another SongFinder request."""
    global _last_call
    with _call_lock:
        wait = _last_call + _interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()


def _note_rate_limit() -> None:
    global _interval
    with _call_lock:
        _interval = max(_base_interval, _interval * 2.0)


def _note_success() -> None:
    global _interval
    with _call_lock:
        _interval = _base_interval


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    with _cache_lock:
        return _cache.get(key)


def _cache_set(key: str, rec: Dict[str, Any]) -> None:
    with _cache_lock:
        _cache[key] = rec


def to_recognition_clip(src: str, seconds: int = 60) -> str:
    """Mono 64k mp3 of the first N seconds — a few hundred KB, under 10MB."""
    fd, out = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", src, "-t", str(seconds),
             "-ac", "1", "-ar", "44100", "-b:a", "64k", out],
            check=True, capture_output=True,
        )
    except Exception:
        try:
            os.unlink(out)
        except OSError:
            pass
        raise
    return out


def cache_key(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_RETRYABLE = (None, 429, 500, 502, 503, 504)


def identify(path: str, attempts: int = 5, stop_event=None) -> Dict[str, Any]:
    """Transcode -> cache lookup -> throttled retrying recognition."""
    clip = to_recognition_clip(
        path, int(SONGFINDER_CONFIG.get('clip_seconds', 60))
    )
    try:
        key = cache_key(clip)
        cached = _cache_get(key)
        if cached is not None:
            return cached

        for i in range(max(1, int(attempts))):
            if stop_event is not None and stop_event.is_set():
                raise SongFinderCancelledError()
            _wait_for_slot()
            try:
                rec = _sf.identify_file(clip)
            except SongFinderError as e:
                status = e.status
                if status == 429:
                    _note_rate_limit()
                if status in _RETRYABLE and i < attempts - 1:
                    wait = (2 ** i) + random.random()
                    if stop_event is not None and stop_event.wait(wait):
                        raise SongFinderCancelledError()
                    continue
                if status == 429:
                    mark_rate_limited()
                    raise SongFinderRateLimitedError(attempts) from e
                raise
            _note_success()
            _cache_set(key, rec)
            return rec
        raise SongFinderRateLimitedError(attempts)
    finally:
        try:
            os.unlink(clip)
        except OSError:
            pass


def _adapt(rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Map SongFinder's flat record to the shared engine result shape."""
    if not isinstance(rec, dict) or not rec.get("matched"):
        return None
    title = rec.get("title")
    artist = rec.get("artist")
    if not title or not artist:
        return None
    detail = {
        "title": title,
        "artist": artist,
        "album": rec.get("album"),
        "release_date": rec.get("releaseDate"),
        "label": rec.get("label"),
        "artwork_url": rec.get("artworkUrl"),
        "song_link": rec.get("songLink"),
        "engine": rec.get("engine"),
    }
    return {
        "title": title,
        "en_title": None,
        "artist": artist,
        "detail": detail,
        "raw": rec,
        "candidates": [rec],
        "status": {"code": 0, "msg": "ok"},
    }


async def recognize(file_path, stop_event=None) -> Optional[Dict[str, Any]]:
    """Identify a snippet with SongFinder (blocking I/O off the event loop)."""
    if not SONGFINDER_CONFIG.get('enabled', True):
        return None
    if _rate_limited:
        raise SongFinderRateLimitedError(
            int(SONGFINDER_CONFIG.get('attempts', 5))
        )
    try:
        rec = await asyncio.to_thread(
            identify, str(file_path),
            int(SONGFINDER_CONFIG.get('attempts', 5)), stop_event,
        )
    except SongFinderRateLimitedError:
        raise
    except SongFinderCancelledError:
        logger.debug("[SONGFINDER] Recognition cancelled by caller")
        return None
    except SongFinderError as e:
        # Permanent 4xx / exhausted transient errors: a failed engine is a
        # no-match, never a crash of the whole sweep.
        logger.warning(f"[SONGFINDER] Recognition failed: {e}")
        return None
    except Exception as e:
        logger.warning(f"[SONGFINDER] Unexpected error: {e}")
        return None
    return _adapt(rec)
