"""Regression tests for a deliberately cleared (empty) intl.

An empty intl stored in songs.json means "no intl": the resolver must not
fall back to Shazam EN / en_hint, must not display a parenthetical intl, and
must not write one back into songs.json. Brand-new songs still get an intl
on first registration, and other cleared text fields still mean "not set".
"""
import asyncio
import json

import pytest

import server
import song_db
import song_resolver


class _FakeRequest:
    """Minimal stand-in for aiohttp's request (only .post() is used)."""

    def __init__(self, post_data):
        self._post_data = post_data

    async def post(self):
        return self._post_data


class _FakeShazamEn:
    """track_about() that fails the test if called unexpectedly."""

    def __init__(self, title=None):
        self.title = title
        self.calls = 0

    async def track_about(self, track_id):
        self.calls += 1
        if self.title is None:
            raise AssertionError("Shazam EN must not be queried for a stored intl")
        return {'title': self.title}


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Keep tests away from the real songs.json and results.txt."""
    path = tmp_path / "songs.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(song_db, "SONG_OVERRIDES_FILE", path)
    monkeypatch.setattr(server, "SONG_OVERRIDES_FILE", path)
    song_db.SONG_OVERRIDES.clear()
    song_db._rebuild_intl_index()
    old_results_path = server.state.results_file_path
    server.state.results_file_path = None
    yield
    song_db.SONG_OVERRIDES.clear()
    song_db._rebuild_intl_index()
    server.state.results_file_path = old_results_path


def _set(data):
    song_db.SONG_OVERRIDES.clear()
    song_db.SONG_OVERRIDES.update(data)
    song_db._rebuild_intl_index()


def _post_edit(entry_key, **fields):
    """Drive /update_song_vars the way the edit modal does (all fields posted)."""
    data = {
        'key': entry_key,
        'intl': fields.get('intl', ''),
        'artist_orig': fields.get('artist_orig', ''),
        'artist_intl': fields.get('artist_intl', ''),
        'info': fields.get('info', ''),
        'remap': fields.get('remap', ''),
        'discard': '0',
        'see_artist': '0',
        'intl_override': '0',
    }
    return asyncio.run(server.handle_update_song_vars(_FakeRequest(data)))


def test_clearing_intl_stores_empty_marker(isolated_db):
    _set({'KOKORO Magic "A to Z"': {'artist_orig': 'Aqours'}})

    _post_edit('KOKORO Magic "A to Z"', artist_orig='Aqours')

    expected = {'intl': '', 'artist_orig': 'Aqours'}
    assert song_db.SONG_OVERRIDES['KOKORO Magic "A to Z"'] == expected
    assert json.loads(song_db.SONG_OVERRIDES_FILE.read_text(encoding='utf-8'))[
        'KOKORO Magic "A to Z"'
    ] == expected


def test_other_cleared_text_fields_still_pop(isolated_db):
    _set({'Song': {'intl': 'Song EN', 'artist_orig': 'Artist', 'info': 'Live'}})

    _post_edit('Song', intl='Song EN', artist_orig='', info='')

    assert song_db.SONG_OVERRIDES['Song'] == {'intl': 'Song EN'}


def test_stored_empty_intl_resolves_without_en_lookup_or_write(isolated_db):
    _set({'KOKORO Magic "A to Z"': {'intl': '', 'artist_orig': 'Aqours'}})
    en = _FakeShazamEn(title='KOKORO Magic \u201cA to Z\u201d')

    result = asyncio.run(song_resolver.resolve_song_name(
        'KOKORO Magic "A to Z"', 'Aqours', '123', en,
    ))

    assert result == 'KOKORO Magic "A to Z" - Aqours'
    assert en.calls == 0
    expected = {'intl': '', 'artist_orig': 'Aqours'}
    assert song_db.SONG_OVERRIDES['KOKORO Magic "A to Z"'] == expected
    # Nothing was discovered, so no save should have been triggered at all.
    assert json.loads(song_db.SONG_OVERRIDES_FILE.read_text(encoding='utf-8')) == {}


def test_new_song_still_gets_intl_on_first_registration(isolated_db):
    en = _FakeShazamEn(title='New Intl')

    result = asyncio.run(song_resolver.resolve_song_name('New Song', 'Artist', '123', en))

    assert result == 'New Song (New Intl) - Artist'
    assert song_db.SONG_OVERRIDES['New Song'] == {
        'intl': 'New Intl', 'artist_orig': 'Artist',
    }
