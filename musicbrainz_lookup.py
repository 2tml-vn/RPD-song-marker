"""
MusicBrainz metadata lookup for the song editor.

Wraps ``musicbrainzngs`` into two small operations used by the HTTP server:

* :func:`search` — find candidate recordings by title (and optional artist).
* :func:`get_fields` — fetch one recording's details and flatten them into a
  deduplicated list of ``{label, value, path}`` entries the user can map onto
  fields of a key in songs.json.

All calls are blocking (the library uses urllib internally), so the server
runs them through ``asyncio.to_thread``. The library's built-in one-request-
per-second rate limit is deliberately left enabled.
"""
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from config import MUSICBRAINZ_CONFIG

try:
    import musicbrainzngs
except ImportError:  # pragma: no cover - dependency is in requirements.txt
    musicbrainzngs = None

logger = logging.getLogger("JRPD")


class MusicBrainzLookupError(Exception):
    """A user-facing failure from the MusicBrainz lookup."""


_INIT_LOCK = threading.Lock()
_initialized = False

_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: Dict[Tuple[str, str, int], Tuple[float, Any]] = {}
_DETAIL_CACHE: Dict[str, Tuple[float, Any]] = {}


def _ensure_init() -> None:
    """Configure musicbrainzngs once, before its first request."""
    global _initialized
    if musicbrainzngs is None:
        raise MusicBrainzLookupError(
            "musicbrainzngs is not installed — run: pip install -r requirements.txt"
        )
    if _initialized:
        return
    with _INIT_LOCK:
        if _initialized:
            return
        musicbrainzngs.set_useragent(
            MUSICBRAINZ_CONFIG["app_name"],
            MUSICBRAINZ_CONFIG["version"],
            MUSICBRAINZ_CONFIG.get("contact") or None,
        )
        # Explicitly keep the default 1 request/second policy. Must be set
        # before the first web service call.
        musicbrainzngs.set_rate_limit()
        _initialized = True
        logger.info("[MBZ] musicbrainzngs initialised")


def _cache_get(cache: Dict[Any, Tuple[float, Any]], key: Any) -> Optional[Any]:
    with _CACHE_LOCK:
        entry = cache.get(key)
        if not entry:
            return None
        if time.monotonic() - entry[0] >= MUSICBRAINZ_CONFIG["cache_ttl"]:
            cache.pop(key, None)
            return None
        return entry[1]


def _cache_put(cache: Dict[Any, Tuple[float, Any]], key: Any, value: Any) -> None:
    with _CACHE_LOCK:
        if len(cache) >= MUSICBRAINZ_CONFIG["cache_max_entries"]:
            oldest = min(cache, key=lambda k: cache[k][0])
            cache.pop(oldest, None)
        cache[key] = (time.monotonic(), value)


def clear_cache() -> None:
    """Drop all cached lookups (also handy for tests)."""
    with _CACHE_LOCK:
        _SEARCH_CACHE.clear()
        _DETAIL_CACHE.clear()


def _wrap_error(exc: Exception) -> MusicBrainzLookupError:
    """Translate a library/network failure into a concise, safe message."""
    if isinstance(exc, MusicBrainzLookupError):
        return exc
    text = str(exc)
    if "503" in text or "ratelimit" in text.lower():
        return MusicBrainzLookupError(
            "MusicBrainz rate limit reached — wait a few seconds and retry."
        )
    if musicbrainzngs is not None and isinstance(exc, musicbrainzngs.NetworkError):
        return MusicBrainzLookupError("Could not reach MusicBrainz — check your connection.")
    logger.warning("[MBZ] Lookup failed: %s", text)
    return MusicBrainzLookupError(f"MusicBrainz lookup failed: {text}")


def _artist_names(recording: Dict[str, Any]) -> List[str]:
    names = []
    for credit in recording.get("artist-credit") or []:
        if isinstance(credit, dict):
            name = credit.get("name") or (credit.get("artist") or {}).get("name")
        elif isinstance(credit, str):
            name = credit
        else:
            name = None
        if name and name not in names:
            names.append(name)
    return names


def full_artist_credit(recording: Dict[str, Any]) -> str:
    """Rebuild MusicBrainz's ``artist-credit`` as one faithful string.

    ``artist-credit`` alternates artist objects with literal join-phrase
    strings (e.g. ``"(cv. "``, ``")、"``). Keep every element in order, with
    no deduplication and no separator of our own: MusicBrainz's phrases
    already carry their own spaces and punctuation. Unlike _artist_names(),
    this preserves repeated phrases such as one ``(cv. `` per voice actor.
    """
    parts = []
    for credit in recording.get("artist-credit") or []:
        if isinstance(credit, dict):
            name = credit.get("name") or (credit.get("artist") or {}).get("name")
        elif isinstance(credit, str):
            name = credit
        else:
            name = None
        if name:
            parts.append(name)
    return "".join(parts).strip()


def _normalize_search(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    results = []
    for rec in (data or {}).get("recording-list") or []:
        if not isinstance(rec, dict):
            continue
        releases = [
            rel.get("title")
            for rel in (rec.get("release-list") or [])
            if isinstance(rel, dict) and rel.get("title")
        ]
        first_release = next(
            (rel for rel in (rec.get("release-list") or []) if isinstance(rel, dict)),
            {},
        )
        results.append({
            "id": rec.get("id", ""),
            "score": rec.get("score"),
            "title": rec.get("title", ""),
            "disambiguation": rec.get("disambiguation", ""),
            "artists": _artist_names(rec),
            "artist_credit": full_artist_credit(rec),
            "releases": releases[:5],
            "release_date": first_release.get("date", ""),
            "length": rec.get("length"),
        })
    return results


def search(query: str, artist: Optional[str] = None, limit: Optional[int] = None) -> Dict[str, Any]:
    """Search for recordings. Returns ``{"results": [...], ...}``.

    If a plain recording search finds nothing, retry using the ``alias`` field
    (MusicBrainz stores many Japanese/romanized titles as aliases).
    """
    query = (query or "").strip()
    if not query:
        raise MusicBrainzLookupError("Enter a song title to search.")
    artist = (artist or "").strip()
    try:
        wanted = int(limit or 0)
    except (TypeError, ValueError):
        wanted = 0
    wanted = wanted or MUSICBRAINZ_CONFIG["limit"]
    wanted = max(1, min(wanted, MUSICBRAINZ_CONFIG["max_limit"]))

    cache_key = (query.lower(), artist.lower(), wanted)
    cached = _cache_get(_SEARCH_CACHE, cache_key)
    if cached is not None:
        return cached

    _ensure_init()
    fields: Dict[str, Any] = {"recording": query, "limit": wanted}
    if artist:
        fields["artist"] = artist
    try:
        data = musicbrainzngs.search_recordings(**fields)
    except Exception as exc:
        raise _wrap_error(exc)

    results = _normalize_search(data)
    if not results:
        # Second chance: titles known only as aliases.
        alias_fields = {"alias": query, "limit": wanted}
        if artist:
            alias_fields["artist"] = artist
        try:
            alias_data = musicbrainzngs.search_recordings(**alias_fields)
        except Exception as exc:
            logger.debug("[MBZ] Alias fallback failed: %s", exc)
            alias_data = {}
        results = _normalize_search(alias_data)

    out = {"query": query, "artist": artist, "results": results}
    _cache_put(_SEARCH_CACHE, cache_key, out)
    return out


def _add_field(fields: List[Dict[str, str]], seen: set, label: str,
               value: Any, path: str) -> None:
    """Append a normalized field, skipping blanks and duplicate label/values."""
    if value is None:
        return
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return
    elif isinstance(value, (int, float)):
        value = str(value)
    else:
        return
    key = (label, value)
    if key in seen:
        return
    seen.add(key)
    fields.append({"label": label, "value": value, "path": path})


def _format_length(length: Any) -> str:
    """Render a millisecond duration as m:ss (or h:mm:ss)."""
    try:
        seconds = int(length) // 1000
    except (TypeError, ValueError):
        return str(length)
    mins, secs = divmod(seconds, 60)
    if mins >= 60:
        hours, mins = divmod(mins, 60)
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def flatten_recording(rec: Dict[str, Any]) -> List[Dict[str, str]]:
    """Flatten a MusicBrainz recording dict into selectable label/value pairs."""
    fields: List[Dict[str, str]] = []
    seen = set()

    _add_field(fields, seen, "Recording title", rec.get("title"), "recording.title")
    _add_field(fields, seen, "Disambiguation", rec.get("disambiguation"),
               "recording.disambiguation")
    _add_field(fields, seen, "MusicBrainz ID (MBID)", rec.get("id"), "recording.id")
    if rec.get("length"):
        _add_field(fields, seen, "Length", _format_length(rec["length"]),
                   "recording.length")

    # Faithful full credit string (join phrases and repeated occurrences
    # preserved), as one selectable value for a single songs.json field.
    _add_field(fields, seen, "Artist credit (full)", full_artist_credit(rec),
               "recording.artist-credit[]")

    for credit in rec.get("artist-credit") or []:
        if not isinstance(credit, dict):
            continue
        artist = credit.get("artist") or {}
        _add_field(fields, seen, "Artist", credit.get("name") or artist.get("name"),
                   "recording.artist-credit[].name")
        _add_field(fields, seen, "Artist name", artist.get("name"),
                   "recording.artist-credit[].artist.name")
        _add_field(fields, seen, "Artist sort name", artist.get("sort-name"),
                   "recording.artist-credit[].artist.sort-name")
        _add_field(fields, seen, "Artist disambiguation", artist.get("disambiguation"),
                   "recording.artist-credit[].artist.disambiguation")
        for alias in artist.get("alias-list") or []:
            if isinstance(alias, dict):
                _add_field(fields, seen, "Artist alias", alias.get("alias"),
                           "recording.artist-credit[].artist.alias-list[].alias")

    for alias in rec.get("alias-list") or []:
        if isinstance(alias, dict):
            _add_field(fields, seen, "Recording alias", alias.get("alias"),
                       "recording.alias-list[].alias")

    for tag in rec.get("tag-list") or []:
        if isinstance(tag, dict):
            _add_field(fields, seen, "Tag", tag.get("name"), "recording.tag-list[].name")

    for rel in rec.get("release-list") or []:
        if not isinstance(rel, dict):
            continue
        _add_field(fields, seen, "Release title", rel.get("title"),
                   "recording.release-list[].title")
        _add_field(fields, seen, "Release date", rel.get("date"),
                   "recording.release-list[].date")
        _add_field(fields, seen, "Release status", rel.get("status"),
                   "recording.release-list[].status")
        _add_field(fields, seen, "Release country", rel.get("country"),
                   "recording.release-list[].country")
        _add_field(fields, seen, "Release disambiguation", rel.get("disambiguation"),
                   "recording.release-list[].disambiguation")
        group = rel.get("release-group") or {}
        if isinstance(group, dict):
            _add_field(fields, seen, "Release group title", group.get("title"),
                       "recording.release-list[].release-group.title")

    return fields


def get_fields(mbid: str) -> Dict[str, Any]:
    """Fetch one recording's details and return its mappable fields.

    Includes are requested on demand (only for the candidate the user picks),
    so a search of N results costs one request, not N.
    """
    mbid = (mbid or "").strip()
    if not mbid:
        raise MusicBrainzLookupError("No recording selected.")

    cached = _cache_get(_DETAIL_CACHE, mbid)
    if cached is not None:
        return cached

    _ensure_init()
    try:
        data = musicbrainzngs.get_recording_by_id(
            mbid,
            includes=["artists", "releases", "aliases", "tags"],
        )
    except Exception as exc:
        raise _wrap_error(exc)

    rec = (data or {}).get("recording") or {}
    out = {
        "id": mbid,
        "title": rec.get("title", ""),
        "fields": flatten_recording(rec),
    }
    _cache_put(_DETAIL_CACHE, mbid, out)
    return out
