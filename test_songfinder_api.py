"""Tests for the SongFinder engine adapter (cache, retries, cooldown)."""
import asyncio
import hashlib
import time
from pathlib import Path

import pytest
from songfinderdev import SongFinderError

import songfinder_api as sfapi
from config import SONGFINDER_CONFIG


@pytest.fixture(autouse=True)
def reset_sf():
    sfapi._cache.clear()
    sfapi.clear_rate_limit()
    SONGFINDER_CONFIG['enabled'] = True
    yield
    sfapi._cache.clear()
    sfapi.clear_rate_limit()
    SONGFINDER_CONFIG['enabled'] = True


def _clip(monkeypatch, tmp_path, data=b"fake-audio"):
    p = tmp_path / "clip.mp3"
    p.write_bytes(data)
    monkeypatch.setattr(sfapi, "to_recognition_clip", lambda *a, **kw: str(p))
    return p


def test_adapter_matches_shared_engine_contract():
    rec = {
        "matched": True, "title": "Song", "artist": "Artist",
        "album": "Album", "releaseDate": "2024", "engine": "rapidapi",
    }
    out = sfapi._adapt(rec)
    assert out["title"] == "Song"
    assert out["artist"] == "Artist"
    assert out["detail"]["album"] == "Album"
    assert out["detail"]["release_date"] == "2024"
    assert out["raw"] is rec
    assert sfapi._adapt({"matched": False}) is None


def test_negative_result_is_cached(monkeypatch, tmp_path):
    _clip(monkeypatch, tmp_path)
    calls = []

    def fake_identify(path):
        calls.append(path)
        return {"matched": False}

    monkeypatch.setattr(sfapi._sf, "identify_file", fake_identify)
    monkeypatch.setattr(sfapi, "_wait_for_slot", lambda: None)

    assert asyncio.run(sfapi.recognize("dummy.mp3")) is None
    # identify() removes the temp clip in finally; hash the same bytes here.
    key = hashlib.sha256(b"fake-audio").hexdigest()
    assert key in sfapi._cache
    assert sfapi._cache[key]["matched"] is False

    # A second call is served from the negative cache — no second request.
    assert asyncio.run(sfapi.recognize("dummy.mp3")) is None
    assert len(calls) == 1


def test_permanent_4xx_is_not_retried(monkeypatch, tmp_path):
    _clip(monkeypatch, tmp_path)
    calls = []

    def bad_request(path):
        calls.append(path)
        raise SongFinderError("file too large", 413)

    monkeypatch.setattr(sfapi._sf, "identify_file", bad_request)
    monkeypatch.setattr(sfapi, "_wait_for_slot", lambda: None)

    # Permanent 4xx is surfaced as a no-match, not a sweep-killing exception.
    assert asyncio.run(sfapi.recognize("dummy.mp3")) is None
    assert len(calls) == 1  # no retry


def test_exhausted_429_raises_rate_limited(monkeypatch, tmp_path):
    _clip(monkeypatch, tmp_path)
    calls = []

    def limited(path):
        calls.append(path)
        raise SongFinderError("slow down", 429)

    monkeypatch.setattr(sfapi._sf, "identify_file", limited)
    monkeypatch.setattr(sfapi, "_wait_for_slot", lambda: None)
    monkeypatch.setattr(sfapi.time, "sleep", lambda _: None)

    with pytest.raises(sfapi.SongFinderRateLimitedError):
        asyncio.run(sfapi.recognize("dummy.mp3"))
    assert len(calls) == int(SONGFINDER_CONFIG['attempts'])
    assert sfapi.rate_limited() is True


def test_rate_limit_fast_exit_makes_no_request(monkeypatch):
    sfapi.mark_rate_limited()

    def boom(*args, **kwargs):
        raise AssertionError("no HTTP allowed after cooldown")

    monkeypatch.setattr(sfapi._sf, "identify_file", boom)
    with pytest.raises(sfapi.SongFinderRateLimitedError):
        asyncio.run(sfapi.recognize("dummy.mp3"))


def test_cooldown_interval_grows_on_429_and_resets_on_success():
    base = float(SONGFINDER_CONFIG['min_interval'])
    assert sfapi._interval == base
    sfapi._note_rate_limit()
    assert sfapi._interval > base
    sfapi._note_success()
    assert sfapi._interval == base
