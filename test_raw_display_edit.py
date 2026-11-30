"""Raw display/output regression tests.

Identified song text is written to results.txt verbatim: no CV stripping and
no space collapsing in artist/title strings. Row -> key reverse matching must
still handle results.txt rows written before that change (CV-stripped artist),
and must never fabricate a key from display text.
"""
import asyncio
import json

import pytest

import server
import song_db
from audio_utils import format_display_name


@pytest.fixture
def overrides(tmp_path, monkeypatch):
    """Isolate the in-memory DB and redirect saves to tmp."""
    monkeypatch.setattr(song_db, "SONG_OVERRIDES_FILE", tmp_path / "songs.json")
    song_db.SONG_OVERRIDES.clear()
    song_db._rebuild_intl_index()
    yield song_db.SONG_OVERRIDES
    song_db.SONG_OVERRIDES.clear()
    song_db._rebuild_intl_index()


class _FakeRequest:
    def __init__(self, query):
        self.query = query


def test_format_display_name_preserves_raw_spacing():
    assert format_display_name("Song", None, "Artist  With  Spaces") == \
        "Song - Artist  With  Spaces"


def test_to_results_file_text_is_verbatim():
    value = "A (CV. X) - Artist  Two  Spaces"
    assert server.to_results_file_text(value) == value
    assert server.to_results_file_text("Unidentified") == ""
    assert server.to_results_file_text(None) == ""


def test_reverse_match_handles_raw_and_legacy_cv_stripped_rows(overrides):
    key = "Aqours Pirates Desire (小原鞠莉 Solo Ver.)"
    overrides[key] = {
        "intl": "Aqours Pirates Desire (Mari Ohara Solo Version)",
        "artist_orig": "小原鞠莉 (CV.鈴木愛奈)",
    }
    song_db._rebuild_intl_index()

    raw = format_display_name(key, overrides[key]["intl"], overrides[key]["artist_orig"])
    assert raw == (
        "Aqours Pirates Desire (小原鞠莉 Solo Ver.) "
        "(Aqours Pirates Desire (Mari Ohara Solo Version)) - 小原鞠莉 (CV.鈴木愛奈)"
    )
    legacy = server._legacy_display_for_match(raw)
    assert "(CV" not in legacy

    # New raw rows match directly; old CV-stripped rows match via the shim.
    assert server._exact_display_to_key(raw) == key
    assert server._exact_display_to_key(legacy) == key


def test_reverse_match_handles_legacy_collapsed_spaces(overrides):
    key = "Raw  Artist Song"
    overrides[key] = {"artist_orig": "Some  Artist"}
    song_db._rebuild_intl_index()

    raw = format_display_name(key, None, overrides[key]["artist_orig"])
    assert "  " in raw  # output is verbatim
    legacy = "Raw Artist Song - Some Artist"  # old collapsed row text

    assert server._exact_display_to_key(raw) == key
    assert server._exact_display_to_key(legacy) == key


def test_row_key_lookup_never_fabricates_a_key(monkeypatch, overrides):
    monkeypatch.setattr(server.state, "results_keys", {})
    resp = asyncio.run(server.handle_song_key_from_display(_FakeRequest({
        "display": "Something Unregistered - Nobody", "ts": "",
    })))
    assert json.loads(resp.text)["key"] is None


def test_row_key_lookup_keeps_a_real_heuristic_key(monkeypatch, overrides):
    overrides["A B"] = {}
    song_db._rebuild_intl_index()
    monkeypatch.setattr(server.state, "results_keys", {})
    resp = asyncio.run(server.handle_song_key_from_display(_FakeRequest({
        "display": "A B - Someone Else", "ts": "",
    })))
    assert json.loads(resp.text) == {"key": "A B", "exact": False}
