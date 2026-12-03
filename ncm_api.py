"""NetEase Cloud Music recognition via the external ``ncmrecognize`` CLI.

The CLI does local fingerprinting and sends one small POST per call, so this
module adds three guardrails around it:

* jittered spacing between calls (NetEase risk-control is IP/behaviour based);
* an in-process cooldown after risk-control signals (``code: -460``, empty or
  unparseable responses, HTTP 403/503) — we never retry into a ban;
* an on-disk cache keyed by the audio bytes so the same clip is never asked
  about twice, even across restarts.

``recognize()`` returns the same shape as the other engines in
``identifier.py``: ``{title, artist, en_title, detail, candidates, raw,
status}`` or ``None`` when there is no match. Throttle signals raise
:class:`NcmThrottledError` so the pipeline can skip this engine and fall
through instead of recording a misleading "no match".
"""
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from config import NCM_CONFIG

logger = logging.getLogger("JRPD")


class NcmThrottledError(Exception):
    """NetEase risk-control / soft-throttle signal — stop asking for a while."""

    def __init__(self, reason: str, code: Any = None) -> None:
        self.reason = reason
        self.code = code
        super().__init__(f"NetEase throttled ({reason}, code={code})")


class NcmCancelledError(Exception):
    """Recognition aborted by a caller-supplied stop event."""


# Process-wide call pacing / cooldown. The auto pass and the re-identify job
# run on different event loops, so all access is lock-protected.
_state_lock = threading.Lock()
_last_call = 0.0
_cooldown_until = 0.0


def rate_limited() -> bool:
    """True while a risk-control cooldown is active (no CLI call allowed)."""
    with _state_lock:
        return time.monotonic() < _cooldown_until


def cooldown_remaining() -> float:
    """Seconds left in the current cooldown, or 0."""
    with _state_lock:
        return max(0.0, _cooldown_until - time.monotonic())


def mark_cooldown(reason: str, code: Any = None, seconds: Optional[float] = None) -> None:
    """Block further NetEase calls for the configured penalty window."""
    global _cooldown_until
    wait = NCM_CONFIG.get('cooldown_seconds', 600.0) if seconds is None else seconds
    with _state_lock:
        _cooldown_until = max(_cooldown_until, time.monotonic() + wait)
    logger.warning(
        "[NCM] Risk-control signal (%s, code=%s) — pausing NetEase for %.0fs",
        reason, code, wait,
    )


def clear_cooldown() -> None:
    """Clear the cooldown (used by an explicit fresh rescan)."""
    global _cooldown_until
    with _state_lock:
        _cooldown_until = 0.0


# Persistent cache: sha256(clip bytes) -> normalized result (or None for a
# definitive no-match). Written atomically so a crash cannot corrupt it.
_cache_lock = threading.Lock()
_cache: Dict[str, Any] = {}
_cache_loaded = False


def _cache_path() -> Path:
    return Path(NCM_CONFIG['cache_file'])


def _load_cache() -> None:
    global _cache, _cache_loaded
    with _cache_lock:
        if _cache_loaded:
            return
        _cache_loaded = True
        path = _cache_path()
        try:
            if path.exists():
                with path.open('r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    _cache = data
                    logger.info("[NCM] Loaded %d cached recognition(s)", len(_cache))
        except (OSError, json.JSONDecodeError) as e:
            logger.debug("[NCM] Could not load cache: %s", e)


def _save_cache() -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".ncm_cache.", suffix=".tmp")
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(_cache, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _clip_key(file_path) -> str:
    h = hashlib.sha256()
    with open(file_path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


_HTTP_THROTTLE_RE = re.compile(r'\b(403|503)\b')


def _json_from_stdout(stdout: str) -> Optional[Dict[str, Any]]:
    """Decode the first JSON object in stdout, ignoring CLI diagnostics."""
    if not stdout or not stdout.strip():
        return None
    start = stdout.find('{')
    if start < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(stdout[start:])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _song_parts(item: Any):
    song = (item or {}).get('song') or {}
    title = song.get('name')
    artists = [
        a.get('name') for a in (song.get('artists') or [])
        if isinstance(a, dict) and a.get('name')
    ]
    return title, artists, song


def _normalize(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    code = payload.get('code')
    if code == -460 or str(code) == '-460':
        mark_cooldown("risk control", code=-460)
        raise NcmThrottledError("risk control", code=-460)

    if code != 200 and str(code) != '200':
        # code 400 is a malformed fingerprint (bad duration), not a rate
        # issue: log it but do not start a cooldown.
        logger.debug("[NCM] Response code %s: %s", code, payload.get('message'))
        return None

    results = (payload.get('data') or {}).get('result') or []
    if not results:
        return None

    title, artists, song = _song_parts(results[0])
    if not title or not artists:
        return None

    # The NetEase alias is commonly the romanized title (e.g. "Syousou
    # Android" for "焦燥アンドロイド"). Feed it to resolve_song_name as the
    # international-title hint. startTime is deliberately ignored.
    en_title = None
    for alias in song.get('alias') or []:
        if isinstance(alias, str) and alias and alias != title:
            en_title = alias
            break

    artist = ", ".join(artists)
    candidates = []
    for item in results:
        cand_title, cand_artists, cand_song = _song_parts(item)
        if cand_title:
            candidates.append({
                "title": cand_title,
                "artist": ", ".join(cand_artists),
                "album": (cand_song.get('album') or {}).get('name'),
                "track_id": cand_song.get('id'),
            })

    return {
        "title": title,
        "artist": artist,
        "en_title": en_title,
        "detail": {
            "title": title,
            "artist": artist,
            "track_id": song.get('id'),
            "album": (song.get('album') or {}).get('name'),
        },
        "candidates": candidates,
        "raw": song,
        "status": {"code": code},
    }


def parse_response(stdout: str) -> Optional[Dict[str, Any]]:
    """Parse ncmrecognize stdout into an engine result, or raise on throttle.

    Only a *truly empty* response is treated as risk control. Non-empty but
    unparseable output is usually a plain CLI message (e.g. "no result"), so
    it is a no-match — not a reason to pause the engine for ten minutes.
    """
    if not stdout or not stdout.strip():
        mark_cooldown("empty response")
        raise NcmThrottledError("empty response")
    payload = _json_from_stdout(stdout)
    if payload is None:
        logger.debug("[NCM] Unparseable CLI output (not a throttle signal): %s", stdout[:200])
        return None
    return _normalize(payload)


async def _pace(stop_event=None) -> None:
    """Wait for a jittered slot between calls, reserving it atomically."""
    global _last_call
    low = float(NCM_CONFIG.get('min_interval', 2.0))
    high = float(NCM_CONFIG.get('max_interval', 5.0))
    if high < low:
        low, high = high, low
    while True:
        with _state_lock:
            now = time.monotonic()
            wait = _last_call + random.uniform(low, high) - now
            if wait <= 0:
                _last_call = now
                return
        if stop_event is not None and stop_event.is_set():
            raise NcmCancelledError()
        # Poll in short slices so cancellation stays responsive.
        await asyncio.sleep(min(wait, 0.2) if stop_event is not None else wait)


async def recognize(file_path, command=None, timeout=None, stop_event=None) -> Optional[Dict[str, Any]]:
    """Recognize an audio file with ncmrecognize.

    Returns a normalized result dict, ``None`` for a definitive no-match,
    raises :class:`NcmThrottledError` on risk-control signals, and raises
    :class:`NcmCancelledError` when ``stop_event`` is set while pacing.
    """
    if rate_limited():
        raise NcmThrottledError("cooldown active")

    cmd = command or NCM_CONFIG.get('command') or 'ncmrecognize'
    budget = float(timeout if timeout is not None else NCM_CONFIG.get('timeout', 60.0))

    try:
        key = await asyncio.to_thread(_clip_key, file_path)
    except OSError as e:
        logger.debug("[NCM] Cannot read %s: %s", file_path, e)
        return None

    _load_cache()
    with _cache_lock:
        if key in _cache:
            result = _cache[key]
            logger.debug("[NCM] Cache hit for %s", key[:12])
            return result

    await _pace(stop_event)
    if rate_limited():
        # Another task may have hit a risk-control signal while we waited.
        raise NcmThrottledError("cooldown active")

    try:
        proc = await asyncio.to_thread(
            subprocess.run, [cmd, str(file_path)],
            capture_output=True,
            # The CLI emits UTF-8 JSON containing Japanese titles. Letting
            # subprocess use the Windows locale (cp932) crashes its reader
            # thread with UnicodeDecodeError and leaves stdout empty, which
            # would look like a risk-control "silent ban".
            encoding='utf-8', errors='replace', timeout=budget,
        )
    except subprocess.TimeoutExpired:
        # Local fingerprinting/CLI slowness is not a NetEase penalty signal.
        logger.warning("[NCM] CLI timed out after %.0fs — treating as no-match", budget)
        return None
    except FileNotFoundError:
        logger.warning("[NCM] CLI not found on PATH: %s (set NCM_COMMAND to its full path)", cmd)
        return None
    except Exception as e:
        logger.debug("[NCM] CLI error: %s", e)
        return None

    if stop_event is not None and stop_event.is_set():
        return None

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    if proc.returncode != 0:
        # Only a soft-throttle HTTP status, or a completely silent failure,
        # counts as risk control. A normal CLI error is just a no-match.
        if _HTTP_THROTTLE_RE.search(stderr) or (not stdout.strip() and not stderr.strip()):
            mark_cooldown(f"CLI exit {proc.returncode}")
            raise NcmThrottledError(f"CLI exit {proc.returncode}")
        logger.debug("[NCM] CLI exit %d: %s", proc.returncode, stderr[:200])
        return None

    if not stdout.strip():
        # Empty stdout plus an ordinary error message is a CLI-side problem,
        # not a NetEase ban. Empty *and* silent is the classic silent ban.
        if _HTTP_THROTTLE_RE.search(stderr) or not stderr.strip():
            mark_cooldown("empty response")
            raise NcmThrottledError("empty response")
        logger.debug("[NCM] CLI produced no stdout: %s", stderr[:200])
        return None

    result = parse_response(stdout)

    with _cache_lock:
        _cache[key] = result  # None is a cached definitive no-match
        try:
            _save_cache()
        except OSError as e:
            logger.debug("[NCM] Could not persist cache: %s", e)
    return result
