"""Offline tests for the MusicBrainz metadata lookup helper and endpoints."""
import asyncio

import pytest

import musicbrainz_lookup as mbz
import server

MBID = "9f9f9f9f-1111-2222-3333-444444444444"

# An artist-credit with repeated join-phrase strings: three "(cv. " phrases,
# one per character/voice-actor pair. MusicBrainz stores these as literal
# elements between the credited artists.
MULTI_CREDIT = {
    "id": MBID,
    "title": "Future style",
    "artist-credit": [
        {"name": "高坂穂乃果", "artist": {"name": "高坂穂乃果", "sort-name": "Kosaka Honoka"}},
        " (cv. ",
        {"name": "新田恵海", "artist": {"name": "新田恵海", "sort-name": "Nitta Emi"}},
        ")、",
        {"name": "南ことり", "artist": {"name": "南ことり"}},
        " (cv. ",
        {"name": "内田彩", "artist": {"name": "内田彩"}},
        ")、",
        {"name": "園田海未", "artist": {"name": "園田海未"}},
        " (cv. ",
        {"name": "三森すずこ", "artist": {"name": "三森すずこ"}},
        ")",
    ],
}
EXPECTED_CREDIT = (
    "高坂穂乃果 (cv. 新田恵海)、南ことり (cv. 内田彩)、園田海未 (cv. 三森すずこ)"
)


SAMPLE_SEARCH = {
    "recording-list": [
        {
            "id": MBID,
            "score": 100,
            "title": "Bad Apple!!",
            "disambiguation": "",
            "length": 152000,
            "artist-credit": [
                {
                    "name": "Alstroemeria Records",
                    "artist": {
                        "id": "aaaaaaaa-1111-2222-3333-444444444444",
                        "name": "Alstroemeria Records",
                        "sort-name": "Alstroemeria Records",
                    },
                }
            ],
            "release-list": [{"title": "Lovelight", "date": "2007-05-20"}],
        }
    ]
}

SAMPLE_DETAIL = {
    "recording": {
        "id": MBID,
        "title": "Bad Apple!!",
        "disambiguation": "album version",
        "length": 152000,
        "artist-credit": [
            {
                "name": "Alstroemeria Records",
                "artist": {
                    "name": "Alstroemeria Records",
                    "sort-name": "Alstroemeria Records",
                    "alias-list": [{"alias": "Alstroemeria"}],
                },
            }
        ],
        "alias-list": [{"alias": "Bad Apple"}, {"alias": "Bad Apple"}],
        "tag-list": [{"name": "vocaloid"}],
        "release-list": [
            {
                "title": "Lovelight",
                "date": "2007-05-20",
                "status": "Official",
                "country": "JP",
            },
            {
                # Duplicate title/date: should be deduplicated.
                "title": "Lovelight",
                "date": "2007-05-20",
                "status": "Official",
                "country": "JP",
            },
        ],
    }
}


class FakeMB:
    """Minimal stand-in for musicbrainzngs (no network calls in tests)."""

    class NetworkError(Exception):
        pass

    def __init__(self):
        self.search_calls = []
        self.detail_calls = []
        self.search_result = SAMPLE_SEARCH
        self.search_queue = None
        self.detail_result = SAMPLE_DETAIL
        self.raise_search = None
        self.raise_detail = None

    def set_useragent(self, *args, **kwargs):
        pass

    def set_rate_limit(self, *args, **kwargs):
        pass

    def search_recordings(self, **kwargs):
        self.search_calls.append(kwargs)
        if self.raise_search:
            raise self.raise_search
        if self.search_queue is not None:
            return self.search_queue.pop(0) if self.search_queue else {}
        return self.search_result

    def get_recording_by_id(self, mbid, includes=None):
        self.detail_calls.append((mbid, includes))
        if self.raise_detail:
            raise self.raise_detail
        return self.detail_result


@pytest.fixture
def fake_mbz(monkeypatch):
    fake = FakeMB()
    monkeypatch.setattr(mbz, "musicbrainzngs", fake)
    monkeypatch.setattr(mbz, "_initialized", False)
    mbz.clear_cache()
    yield fake
    mbz.clear_cache()


def test_search_normalizes_candidates_and_caches(fake_mbz):
    out = mbz.search("Bad Apple!!", "Alstroemeria Records", 5)

    assert out["results"][0]["id"] == MBID
    assert out["results"][0]["title"] == "Bad Apple!!"
    assert out["results"][0]["artists"] == ["Alstroemeria Records"]
    assert out["results"][0]["artist_credit"] == "Alstroemeria Records"
    assert out["results"][0]["releases"] == ["Lovelight"]
    assert fake_mbz.search_calls[-1]["artist"] == "Alstroemeria Records"
    assert fake_mbz.search_calls[-1]["limit"] == 5

    # Identical query is served from the in-memory cache.
    mbz.search("Bad Apple!!", "Alstroemeria Records", 5)
    assert len(fake_mbz.search_calls) == 1


def test_search_falls_back_to_alias(fake_mbz):
    fake_mbz.search_queue = [{"recording-list": []}, SAMPLE_SEARCH]

    out = mbz.search("Bad Apple", limit=5)

    assert out["results"]
    assert "alias" in fake_mbz.search_calls[1]
    assert fake_mbz.search_calls[1]["alias"] == "Bad Apple"


def test_get_fields_flattens_dedupes_and_formats(fake_mbz):
    out = mbz.get_fields(MBID)

    pairs = [(f["label"], f["value"]) for f in out["fields"]]
    assert ("Recording title", "Bad Apple!!") in pairs
    assert ("Artist sort name", "Alstroemeria Records") in pairs
    assert ("Artist alias", "Alstroemeria") in pairs
    assert ("Recording alias", "Bad Apple") in pairs
    assert ("Release title", "Lovelight") in pairs
    assert ("Artist credit (full)", "Alstroemeria Records") in pairs
    assert ("Tag", "vocaloid") in pairs
    assert ("Length", "2:32") in pairs
    # Duplicate alias and release title values are collapsed.
    assert pairs.count(("Recording alias", "Bad Apple")) == 1
    assert pairs.count(("Release title", "Lovelight")) == 1
    assert all(f["path"] for f in out["fields"])

    assert fake_mbz.detail_calls[0][0] == MBID
    assert "aliases" in fake_mbz.detail_calls[0][1]
    assert "tags" in fake_mbz.detail_calls[0][1]


def test_full_credit_preserves_repeated_join_phrases(fake_mbz):
    # Search results carry the faithful credit string.
    result = mbz._normalize_search({"recording-list": [MULTI_CREDIT]})[0]
    assert result["artist_credit"] == EXPECTED_CREDIT
    assert EXPECTED_CREDIT.count("(cv.") == 3
    # The legacy flat list still dedupes repeated phrases — it is not used
    # for the displayed credit anymore.
    assert result["artists"].count(" (cv. ") == 1

    # The same string is selectable from the detail mapping table.
    fake_mbz.detail_result = {"recording": MULTI_CREDIT}
    pairs = [(f["label"], f["value"]) for f in mbz.get_fields(MBID)["fields"]]
    assert ("Artist credit (full)", EXPECTED_CREDIT) in pairs


def test_errors_are_user_facing(fake_mbz):
    with pytest.raises(mbz.MusicBrainzLookupError, match="Enter a song title"):
        mbz.search("")

    fake_mbz.raise_search = RuntimeError("HTTP 503 ratelimit exceeded")
    with pytest.raises(mbz.MusicBrainzLookupError, match="rate limit"):
        mbz.search("anything")

    fake_mbz.raise_detail = FakeMB.NetworkError("connection reset")
    with pytest.raises(mbz.MusicBrainzLookupError, match="Could not reach"):
        mbz.get_fields(MBID)

    with pytest.raises(mbz.MusicBrainzLookupError, match="No recording selected"):
        mbz.get_fields("")


def test_search_and_detail_endpoints(fake_mbz, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    def fake_search(query, artist=None, limit=None):
        return {
            "query": query,
            "artist": artist or "",
            "results": [{"id": MBID, "title": "Bad Apple!!"}],
        }

    def fake_get_fields(mbid):
        return {
            "id": mbid,
            "title": "Bad Apple!!",
            "fields": [{"label": "Recording title", "value": "Bad Apple!!",
                        "path": "recording.title"}],
        }

    monkeypatch.setattr(mbz, "search", fake_search)
    monkeypatch.setattr(mbz, "get_fields", fake_get_fields)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            resp = await client.get(
                "/musicbrainz_search", params={"q": "Bad Apple!!", "limit": "5"}
            )
            data = await resp.json()
            assert resp.status == 200
            assert data["ok"] is True
            assert data["results"][0]["title"] == "Bad Apple!!"

            resp = await client.get("/musicbrainz_detail", params={"id": MBID})
            data = await resp.json()
            assert data["ok"] is True
            assert data["fields"][0]["label"] == "Recording title"

            def bad_search(*args, **kwargs):
                raise mbz.MusicBrainzLookupError("boom")

            monkeypatch.setattr(mbz, "search", bad_search)
            resp = await client.get("/musicbrainz_search", params={"q": "x"})
            data = await resp.json()
            assert data == {"ok": False, "error": "boom"}

    asyncio.run(run())
