"""
Remap-resolution regression tests for the see_artist gate.

An explicit `remap` asserts that the detected title and the target entry are
the same song, just with a different name/artist reported. Feat./remix/cover
variants therefore must resolve to the target entry's data even when the
detected artist differs from the target's artist_orig.

Only the *target* gate is bypassed on the remap path. The source entry's
see_artist gate and normal lookups are unchanged. Auto-registration no longer
skips a see_artist-reserved title: it leaves the reserved entry untouched and
records the other recording under an artist-qualified variant key.
"""
import asyncio

import pytest

import song_db
import song_resolver


@pytest.fixture
def overrides(tmp_path, monkeypatch):
    """Isolate the in-memory DB and redirect saves to tmp."""
    monkeypatch.setattr(song_db, "SONG_OVERRIDES_FILE", tmp_path / "songs.json")
    song_db.SONG_OVERRIDES.clear()
    song_db._rebuild_intl_index()
    yield song_db.SONG_OVERRIDES
    song_db.SONG_OVERRIDES.clear()
    song_db._rebuild_intl_index()


def _set(data):
    song_db.SONG_OVERRIDES.clear()
    song_db.SONG_OVERRIDES.update(data)
    song_db._rebuild_intl_index()


def _resolve(title, artist):
    return asyncio.run(song_resolver.resolve_song_name(title, artist))


# --- Remap target with see_artist --------------------------------------------

def test_remap_ignores_target_see_artist_on_artist_mismatch(overrides):
    _set({
        "Shell (feat. Guest)": {"remap": "Canonical"},
        "Canonical": {
            "intl": "Canonical Intl",
            "artist_orig": "Real Artist",
            "see_artist": True,
        },
    })
    # Before the fix this returned the bare "Canonical" string, losing intl/artist.
    assert _resolve("Shell (feat. Guest)", "Guest") == \
        "Canonical (Canonical Intl) - Real Artist"


def test_remap_still_works_when_artist_matches(overrides):
    _set({
        "Shell": {"remap": "Canonical"},
        "Canonical": {
            "intl": "Canonical Intl",
            "artist_orig": "Real Artist",
            "see_artist": True,
        },
    })
    assert _resolve("Shell", "Real Artist") == \
        "Canonical (Canonical Intl) - Real Artist"


def test_remap_target_discard_still_discards(overrides):
    _set({
        "Shell": {"remap": "Canonical"},
        "Canonical": {"discard": True, "see_artist": True},
    })
    assert _resolve("Shell", "Anyone") is None


def test_missing_remap_target_still_returns_raw_target(overrides):
    _set({"Shell": {"remap": "Nowhere"}})
    assert _resolve("Shell", "Anyone") == "Nowhere"


# --- Untouched behavior -------------------------------------------------------

def test_source_see_artist_still_blocks_remap(overrides):
    _set({
        "Shell": {
            "remap": "Canonical",
            "see_artist": True,
            "artist_orig": "Expected Artist",
        },
        "Canonical": {"intl": "Canonical Intl"},
    })
    result = _resolve("Shell", "Wrong Artist")
    # The source gate rejects the shell, so no remap is followed.
    assert "Canonical" not in result


def test_lookup_default_still_enforces_see_artist(overrides):
    _set({"Reserved": {"artist_orig": "Real Artist", "see_artist": True}})
    assert song_db.lookup_song_override("Reserved", "Wrong Artist") == (None, None)
    assert song_db.lookup_song_override("Reserved") == (None, None)
    assert song_db.lookup_song_override("Reserved", "Real Artist")[0] == "Reserved"
    assert song_db.lookup_song_override(
        "Reserved", "Wrong Artist", check_artist=False
    )[0] == "Reserved"


def test_auto_register_keeps_reserved_key_and_adds_a_variant(overrides):
    _set({"Reserved": {"artist_orig": "Real Artist", "see_artist": True}})

    key = song_db.auto_register_song(
        "Reserved", "Some Intl", "Other Artist", None, None
    )

    assert key == "Reserved [Other Artist]"
    assert song_db.SONG_OVERRIDES["Reserved"] == {
        "artist_orig": "Real Artist",
        "see_artist": True,
    }
    assert song_db.SONG_OVERRIDES["Reserved [Other Artist]"] == {
        "title": "Reserved",
        "intl": "Some Intl",
        "artist_orig": "Other Artist",
    }
