"""
Song name resolution logic for JRPD marker system.
Resolves detected song names using overrides and external APIs.
"""
import json
import logging
from typing import Optional, Any
from audio_utils import format_display_name
from shazam_client import ShazamRateLimitedError, call_shazam
from song_db import (
    SONG_OVERRIDES,
    lookup_song_override, auto_register_song,
    save_song_overrides, lookup_in_priority_order,
    entry_display_title
)

logger = logging.getLogger("JRPD")


class ResolvedName(str):
    """Formatted display text that also carries the songs.json key behind it.

    Behaving as a plain string keeps every existing caller and test working;
    `key` lets the identification pipeline bind a results row to its entry
    exactly instead of reverse-parsing the display text afterwards.
    """

    def __new__(cls, display, key=None):
        obj = super().__new__(cls, display)
        obj.key = key
        return obj


def extract_en_title(en_data: Any) -> Optional[str]:
    """
    Extract the English title from Shazam EN API response.
    
    Handles multiple response formats:
    - dict with 'track' key containing 'title'
    - dict with 'title' key directly
    - object with 'title' attribute
    
    Args:
        en_data: Response from shazam_en.track_about()
        
    Returns:
        The title string or None if not found
    """
    if en_data is None:
        return None
    
    # Try dict format with 'track' key
    if isinstance(en_data, dict):
        if 'track' in en_data and isinstance(en_data['track'], dict):
            return en_data['track'].get('title')
        # Try direct 'title' key
        return en_data.get('title')
    
    # Try object attribute
    return getattr(en_data, 'title', None)


async def resolve_song_name(title_clean, artist, track_id=None, shazam_en=None, en_hint=None):
    """
    Resolve a detected song into a formatted display name using overrides and Shazam EN API.
    Also auto-registers new songs into the overrides JSON.
    Returns a ResolvedName (display text plus the entry key it belongs to), or
    None if discard flag is set.
    """
    # Raw registration: the engine-reported title is kept as-is and used as the
    # lookup key / registration name. No paren/version stripping on the key.
    # Shazam EN / en_hint intl titles are also kept raw.
    # Artist name is kept fully raw (no CV-tag stripping or space collapsing).
    logger.info("[RESOLVE] Input: title_clean='%s' artist='%s' track_id=%s en_hint=%s", title_clean, artist, track_id, en_hint)

    # 2. Check songs.json, missed.json, misidentified.json in priority order
    orig_key, override_data, source = lookup_in_priority_order(title_clean, artist)
    logger.info("[RESOLVE] [3-OVERRIDE] Priority lookup: orig_key='%s' source='%s' found=%s", orig_key, source, override_data is not None)
    
    if override_data:
        logger.debug("[RESOLVE] [3-OVERRIDE] Entry data: %s", json.dumps(override_data, ensure_ascii=False))

        # Check for discard flag
        if override_data.get('discard'):
            logger.info("[RESOLVE] [3-OVERRIDE] Discard flag set for '%s' (source: %s) → discarding", orig_key, source)
            return None

        # Check for remap in songs.json — follow the remap target
        remap_target = override_data.get('remap')
        if remap_target:
            logger.info("[RESOLVE] [3-OVERRIDE] Found remap in %s: '%s' → '%s'", source, orig_key, remap_target)
            # Follow the remap. The remap already asserts source == target, so the
            # target's see_artist gate must not block it (feat./remix variants
            # naturally report an artist different from the canonical entry's).
            target_key, target_data = lookup_song_override(
                remap_target, artist, check_artist=False
            )
            if target_data:
                # Check if remap target has discard flag
                if target_data.get('discard'):
                    logger.info("[RESOLVE] [3-OVERRIDE] Remap target '%s' has discard flag → discarding", remap_target)
                    return None
                ori_song = entry_display_title(target_key, target_data)
                int_song = target_data.get('intl')
                info = target_data.get('info')
                ori_artist = target_data.get('artist_orig')
                int_artist = target_data.get('artist_intl')
                result = format_display_name(ori_song, int_song, ori_artist, int_artist, info)
                logger.info("[RESOLVE] [3-OVERRIDE] Remapped to: '%s'", result)
                return ResolvedName(result, target_key)
            else:
                logger.info("[RESOLVE] [3-OVERRIDE] Remap target '%s' not found in songs.json, returning as-is", remap_target)
                return ResolvedName(remap_target, None)

        # The key may be an artist-qualified variant; its `title` is what
        # must be displayed, not the unique key.
        ori_song = entry_display_title(orig_key, override_data)
        
        # Initialize int_song to None - will be set in conditional branches below
        int_song = None
        
        # Resolve international song name
        if override_data.get('intl_override'):
            int_song = override_data.get('intl')
            logger.debug("[RESOLVE] [3-OVERRIDE] intl_override=True → int_song='%s'", int_song)
        else:
            # Use stored intl first, fallback to Shazam EN API
            if 'intl' in override_data:
                int_song = override_data['intl']
                logger.debug("[RESOLVE] [3-OVERRIDE] Using stored intl: '%s'", int_song)
            elif track_id and shazam_en:
                logger.debug("[RESOLVE] [3-OVERRIDE] No stored intl, trying Shazam EN API (track_id=%s)", track_id)
                try:
                    en_data = await call_shazam(
                        "track_about", shazam_en.track_about(int(track_id))
                    )
                    en_title = extract_en_title(en_data)
                    logger.debug("[RESOLVE] [3-OVERRIDE] Shazam EN returned: '%s'", en_title)
                    if en_title and en_title.lower() != ori_song.lower():
                        int_song = en_title
                        logger.debug("[RESOLVE] [3-OVERRIDE] int_song='%s'", int_song)
                        # Skip if intl ended up same as original
                        if int_song and int_song.lower() == ori_song.lower():
                            logger.debug("[RESOLVE] [3-OVERRIDE] intl same as original, discarding")
                            int_song = None
                    else:
                        logger.debug("[RESOLVE] [3-OVERRIDE] Shazam EN title matches original or is empty, skipping")
                except ShazamRateLimitedError as e:
                    logger.warning("[RESOLVE] Shazam EN rate-limited; keeping local intl: %s", e)
                except Exception as e:
                    logger.debug("[RESOLVE] [3-OVERRIDE] Shazam EN API failed: %s", e)
            elif en_hint and en_hint.lower() != ori_song.lower():
                int_song = en_hint
                logger.debug("[RESOLVE] [3-OVERRIDE] Using en_hint as intl fallback: '%s'", int_song)
            else:
                logger.debug("[RESOLVE] [3-OVERRIDE] No intl source available (track_id=%s, shazam_en=%s, en_hint=%s)", track_id, shazam_en is not None, en_hint)

        # Resolve artist - use override values if present, otherwise fall back to detected
        ori_artist = override_data.get('artist_orig') or artist
        int_artist = override_data.get('artist_intl')
        info = override_data.get('info')
        
        logger.info("[RESOLVE] [3-OVERRIDE] Resolved: ori_song='%s' intl='%s' info='%s' ori_artist='%s' int_artist='%s'", ori_song, int_song, info, ori_artist, int_artist)

        # Auto-register to merge any newly discovered fields (e.g., intl from Shazam EN)
        registered_key = auto_register_song(orig_key, int_song, ori_artist, int_artist, info)

        result = format_display_name(ori_song, int_song, ori_artist, int_artist, info)
        logger.info("[RESOLVE] [3-OVERRIDE] Final: '%s'", result)
        return ResolvedName(result, registered_key or orig_key)
    else:
        # No override found — try Shazam EN API for translation
        en_name = None
        if track_id and shazam_en:
            try:
                en_data = await call_shazam(
                    "track_about", shazam_en.track_about(int(track_id))
                )
                en_title = extract_en_title(en_data)
                logger.debug("[RESOLVE] No override. Shazam EN returned: '%s'", en_title)
                if en_title and en_title.lower() != title_clean.lower():
                    en_name = en_title
            except ShazamRateLimitedError as e:
                logger.warning("[RESOLVE] Shazam EN rate-limited; using local name: %s", e)
            except Exception as e:
                logger.debug("[RESOLVE] No override. Shazam EN API failed: %s", e)

        ori_song = title_clean
        int_song = en_name if en_name and en_name.lower() != title_clean.lower() else None
        # Fallback to en_hint from ACRCloud if Shazam EN wasn't available
        if not int_song and en_hint and en_hint.lower() != title_clean.lower():
            int_song = en_hint
            logger.debug("[RESOLVE] [4-NEW] Using en_hint as intl: '%s'", int_song)
        ori_artist = artist

        logger.info("[RESOLVE] [4-NEW] Auto-register: ori_song='%s' intl='%s' artist='%s'", ori_song, int_song, ori_artist)
        # Auto-register in overrides JSON. A title reserved by another artist's
        # see_artist entry is stored under an artist-qualified variant key, so
        # this returns the key the row belongs to (None if unrepresentable).
        registered_key = auto_register_song(ori_song, int_song, ori_artist, None, None)

        result = format_display_name(ori_song, int_song, ori_artist, None, None)
        logger.info("[RESOLVE] [4-NEW] Final: '%s' (key=%s)", result, registered_key)
        return ResolvedName(result, registered_key)