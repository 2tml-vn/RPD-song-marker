"""
Song database management for JRPD marker system.
Handles loading/saving of songs.json
"""
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict

from config import SONG_OVERRIDES_FILE, DISPLAY_FORMAT

logger = logging.getLogger("JRPD")

# Thread lock for in-process synchronization
_file_lock = threading.Lock()


def _atomic_write_json(filepath: Path, data: Dict[str, Any]) -> None:
    """
    Atomically write JSON data to file.

    Uses temp file + rename pattern for atomicity.
    Thread lock is only held during the atomic rename to minimize contention.

    Args:
        filepath: Target file path
        data: Dictionary to write
    """
    # Write to temp file OUTSIDE the lock to minimize lock contention
    temp_fd, temp_path = tempfile.mkstemp(
        dir=filepath.parent,
        prefix=f".{filepath.name}.",
        suffix='.tmp'
    )
    try:
        with os.fdopen(temp_fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        # Only lock during the atomic rename operation
        with _file_lock:
            os.replace(temp_path, filepath)
    except Exception:
        # Clean up temp file on error
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise


# In-memory databases
SONG_OVERRIDES = {}


# Reverse lookup index: intl_name -> orig_key (for O(1) lookups by international name)
_INTL_INDEX = {}

# Variant index: (display_title, artist) -> artist-qualified key. Only entries
# that carry a `title` field are indexed; plain entries are found by their key.
_TITLE_ARTIST_INDEX = {}


def entry_display_title(key, data):
    """Title rendered in display text for an entry.

    Entries may carry an optional `title` when the key has to stay unique (an
    artist-qualified variant of a title another entry reserved); otherwise the
    key itself is the title it has always been.
    """
    title = (data or {}).get('title')
    return title if title else key


def _rebuild_intl_index():
    """Rebuild the reverse lookup indexes from SONG_OVERRIDES."""
    global _INTL_INDEX
    _INTL_INDEX.clear()
    for orig_name, data in SONG_OVERRIDES.items():
        # Artist-qualified variants are resolved by (title, artist); leaving
        # them out keeps intl lookups pointing at the plain entry.
        if data.get('title'):
            continue
        intl = data.get('intl', '')
        if intl:
            _INTL_INDEX[intl] = orig_name
    _rebuild_title_artist_index()


def _rebuild_title_artist_index():
    """Rebuild the display_title/artist -> variant key index."""
    global _TITLE_ARTIST_INDEX
    _TITLE_ARTIST_INDEX.clear()
    for key, data in SONG_OVERRIDES.items():
        title = data.get('title')
        if not title:
            continue
        for artist in (data.get('artist_orig'), data.get('artist_intl')):
            if artist:
                _TITLE_ARTIST_INDEX.setdefault((title, artist), key)


def load_song_overrides():
    """Load song name overrides from JSON file."""
    global SONG_OVERRIDES
    if SONG_OVERRIDES_FILE.exists():
        with open(SONG_OVERRIDES_FILE, "r", encoding="utf-8") as f:
            # Clear existing dict and update in place to preserve the reference
            SONG_OVERRIDES.clear()
            SONG_OVERRIDES.update(json.load(f))
        _rebuild_intl_index()
        logger.info(f"[OVERRIDES] Loaded {len(SONG_OVERRIDES)} entries from {SONG_OVERRIDES_FILE.name}")


def save_song_overrides():
    """Save song name overrides to JSON file (sorted alphabetically by key)."""
    sorted_overrides = dict(sorted(SONG_OVERRIDES.items(), key=lambda x: x[0].lower()))
    _atomic_write_json(SONG_OVERRIDES_FILE, sorted_overrides)
    _rebuild_intl_index()


def load_all_databases():
    """Load all song databases."""
    load_song_overrides()


def lookup_song_override(title, artist=None, check_artist=True):
    """
    Exact-match lookup by original name (key) or intl name.
    Returns (orig_key, data_dict) or (None, None).
    If see_artist=True, only matches if artist matches artist_orig or artist_intl.
    Pass check_artist=False to bypass that gate: an explicit remap already
    asserts that the source and target are the same song, so the target's
    artist restriction must not reject it (feat./remix variants naturally
    report an artist different from the canonical entry's).
    """
    found_key = None
    found_data = None

    if title in SONG_OVERRIDES:
        found_key = title
        found_data = SONG_OVERRIDES[title]
    elif title in _INTL_INDEX:
        # O(1) lookup via reverse index instead of linear scan
        found_key = _INTL_INDEX[title]
        found_data = SONG_OVERRIDES[found_key]

    if found_data and found_data.get('see_artist') and check_artist:
        # Must match artist
        stored_artists = [found_data.get('artist_orig'), found_data.get('artist_intl')]
        if artist and any(a and a == artist for a in stored_artists):
            return found_key, found_data
        else:
            # Artist mismatch - return no match
            return None, None

    return found_key, found_data


def lookup_song_variant(title, artist):
    """Look up the artist-qualified variant of `title` recorded for `artist`.

    Returns (variant_key, data_dict) or (None, None). Variants exist so a title
    reserved by a see_artist entry can still hold other recordings (different
    songs sharing the title) instead of being dropped.
    """
    if not title or not artist:
        return None, None
    key = _TITLE_ARTIST_INDEX.get((title, artist))
    if key and key in SONG_OVERRIDES:
        return key, SONG_OVERRIDES[key]
    return None, None


def _variant_key_for(title, artist):
    """Unique key for a variant entry: 'title [artist]', suffixed on collision."""
    base = f"{title} [{artist}]"
    key = base
    suffix = 2
    while key in SONG_OVERRIDES:
        existing = SONG_OVERRIDES[key]
        if (existing.get('title') or '') == title and existing.get('artist_orig') == artist:
            return key
        key = f"{base} ({suffix})"
        suffix += 1
    return key


def _merge_entry_fields(entry, int_song=None, ori_artist=None, int_artist=None,
                        info=None, title=None):
    """Fill fields that are not set yet. Returns True when the entry changed."""
    updated = False
    if title and not entry.get('title'):
        entry['title'] = title
        updated = True
    if int_song and 'intl' not in entry:
        entry['intl'] = int_song
        updated = True
    if ori_artist and 'artist_orig' not in entry:
        entry['artist_orig'] = ori_artist
        updated = True
    if int_artist and 'artist_intl' not in entry:
        entry['artist_intl'] = int_artist
        updated = True
    if info and 'info' not in entry:
        entry['info'] = info
        updated = True
    return updated


def auto_register_song(ori_song, int_song=None, ori_artist=None, int_artist=None, info=None):
    """Register/merge an identified song and return the key it lives under.

    If the title is free it is registered under the raw title key. If it is
    already present and usable, missing fields are merged into it. If a
    see_artist entry reserves the title for another artist, this recording is
    registered under an artist-qualified variant key (with `title` keeping the
    rendered name unchanged) instead of being dropped — the reserved entry is
    never modified. Returns None only when the song cannot be represented.
    """
    if not ori_song:
        return None

    existing_key, existing_data = lookup_song_override(ori_song, ori_artist)
    if existing_data is None:
        variant_key, variant_data = lookup_song_variant(ori_song, ori_artist)
        if variant_data is not None:
            existing_key, existing_data = variant_key, variant_data

    if existing_data is None and ori_song in SONG_OVERRIDES:
        # The title is reserved by a see_artist entry for a different artist.
        # Keep that entry untouched and give this recording its own record.
        if not ori_artist:
            logger.debug(
                "[OVERRIDES] Cannot register '%s': title reserved for another "
                "artist and the detected artist is empty", ori_song,
            )
            return None
        key = _variant_key_for(ori_song, ori_artist)
        entry = SONG_OVERRIDES.setdefault(key, {})
        _merge_entry_fields(entry, int_song, ori_artist, int_artist, info, title=ori_song)
        save_song_overrides()
        logger.debug(f"[OVERRIDES] Auto-registered variant: {key}")
        return key

    if existing_key and existing_data is not None:
        # Merge missing fields into existing entry
        if _merge_entry_fields(existing_data, int_song, ori_artist, int_artist, info):
            save_song_overrides()
            logger.debug(f"[OVERRIDES] Merged fields for existing: {ori_song}")
        return existing_key

    # Create new entry under the raw title key
    entry = {}
    _merge_entry_fields(entry, int_song, ori_artist, int_artist, info)
    SONG_OVERRIDES[ori_song] = entry
    save_song_overrides()
    logger.debug(f"[OVERRIDES] Auto-registered: {ori_song}")
    return ori_song


# Text fields a songs.json search can offer for filling an edit box, in
# display order (the key itself is prepended separately). Boolean flags
# (discard/see_artist/intl_override) are not text-fillable and are excluded.
_SEARCH_FIELD_LABELS = (
    ("title", "Title"),
    ("intl", "International Name"),
    ("artist_orig", "Original Artist"),
    ("artist_intl", "International Artist"),
    ("info", "Info"),
    ("remap", "Remap to"),
)


def _search_field_text(value):
    """Normalize a stored field to stripped text, or '' if not offerable."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def flatten_songs_entry(key, data):
    """Flatten one songs.json entry into selectable {label, value, path} pairs.

    The key itself comes first so it can be mapped onto any edit box —
    notably Remap, or the Song Key box (rename). Blank values and duplicate
    label/value pairs are skipped, mirroring musicbrainz_lookup.flatten_recording.
    """
    fields = []
    seen = set()

    def _add(label, value, path):
        text = _search_field_text(value)
        if not text or (label, text) in seen:
            return
        seen.add((label, text))
        fields.append({"label": label, "value": text, "path": path})

    _add("Key itself", key, "key")
    for field, label in _SEARCH_FIELD_LABELS:
        _add(label, (data or {}).get(field), field)
    return fields


def search_songs(query, limit=None):
    """Substring-search songs.json (in-memory) by key and text fields.

    Case-insensitive match over the key, title, intl, artists, info and
    remap. Ranking: exact key/intl/title, then key/intl/title prefix, then
    key substring, then substring in any other field; alphabetical within a
    rank. Discarded entries are included as fill sources. Returns
    ``{"query": q, "results": [{"key": ..., "fields": [...]}, ...]}``.
    """
    q = (query or "").strip()
    if not q:
        return {"query": q, "results": []}
    try:
        wanted = int(limit or 0)
    except (TypeError, ValueError):
        wanted = 0
    wanted = max(1, min(wanted or 20, 50))

    needle = q.casefold()
    ranked = []
    for key, data in SONG_OVERRIDES.items():
        data = data if isinstance(data, dict) else {}
        title = _search_field_text(data.get('title'))
        intl = _search_field_text(data.get('intl'))
        others = [
            _search_field_text(data.get(f))
            for f in ('artist_orig', 'artist_intl', 'info', 'remap')
        ]
        key_cf = key.casefold()
        title_cf, intl_cf = title.casefold(), intl.casefold()
        if needle in (key_cf, title_cf, intl_cf):
            rank = 0
        elif key_cf.startswith(needle):
            rank = 1
        elif title_cf.startswith(needle) or intl_cf.startswith(needle):
            rank = 2
        elif needle in key_cf:
            rank = 3
        elif needle in title_cf or needle in intl_cf:
            rank = 4
        elif any(needle in text.casefold() for text in others if text):
            rank = 5
        else:
            continue
        ranked.append((rank, key_cf, key, data))

    # Within a rank prefer the shorter key (the canonical entry over a
    # "… (feat. …)" variant), then alphabetical for determinism.
    ranked.sort(key=lambda item: (item[0], len(item[1]), item[1]))
    results = [
        {"key": key, "fields": flatten_songs_entry(key, data)}
        for _, _, key, data in ranked[:wanted]
    ]
    return {"query": q, "results": results}


def lookup_in_priority_order(title, artist=None):
    """
    Lookup song in songs.json: exact title/intl key first, then the
    artist-qualified variant of that title for this artist.
    Returns (found_key, data_dict, source) or (None, None, None)
    Source is always 'songs' (kept for caller compatibility).
    """
    orig_key, override_data = lookup_song_override(title, artist)
    if override_data:
        return orig_key, override_data, 'songs'

    variant_key, variant_data = lookup_song_variant(title, artist)
    if variant_data:
        return variant_key, variant_data, 'songs'

    return None, None, None
