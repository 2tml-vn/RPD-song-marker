"""
Session-only identification cache tests.

Covers the reuse path added for re-identification:
- the auto pass records only the engines it actually asked (phases short-circuit);
- a re-identify click asks only engines with an empty cache slot;
- when every slot is filled the job is done immediately with no engine calls,
  including cached "no match" / blocked states;
- fresh=1 bypasses the cache;
- a changed gap invalidates the cache;
- a sweep merges kept cached answers with freshly queried engines.
"""
import asyncio
import json
import threading
from pathlib import Path

import pytest

import aha_api
import identifier
import ncm_api
import server
from config import NCM_CONFIG


class _FakeRequest:
    def __init__(self, **query):
        self.query = query


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch):
    server._ident_cache.clear()
    server._identify_jobs.clear()
    server.state.row_gaps.clear()
    server.state.ident_alerts.clear()
    server.state.ident_busy = False
    server.state.row_sources.clear()
    aha_api.clear_rate_limit()
    ncm_api.clear_cooldown()
    # Existing cache-order tests predate NetEase; keep it out of their way.
    # NetEase-specific behaviour is covered in its own tests below.
    monkeypatch.setitem(NCM_CONFIG, 'enabled', False)
    yield
    server._ident_cache.clear()
    server._identify_jobs.clear()
    server.state.row_gaps.clear()
    server.state.ident_alerts.clear()
    server.state.ident_busy = False
    server.state.row_sources.clear()
    aha_api.clear_rate_limit()
    ncm_api.clear_cooldown()


def _start(query):
    """Call /identify_all_start with a fake request and return (json, job)."""
    resp = asyncio.run(server.handle_identify_all_start(_FakeRequest(**query)))
    payload = json.loads(resp.body)
    return payload, server._identify_jobs[payload["job"]]


def test_auto_pass_records_only_engines_it_ran(monkeypatch):
    monkeypatch.setattr(
        identifier.shared_utils, "get_optimal_sliding_windows", lambda gap: [(0.0, 10.0)]
    )

    async def fake_shazam(*args, **kwargs):
        return "Song A - Artist"

    monkeypatch.setattr(identifier, "_identify_with_shazam", fake_shazam)
    events = []

    def on_result(engine, raw_hits, **kwargs):
        events.append((engine, kwargs))

    result = asyncio.run(identifier.identify_song(
        None, None, Path("audio.mp3"), 0.0, 10.0, Path("."),
        target="1:30", on_engine_result=on_result,
    ))

    assert result == "Song A - Artist"
    # Shazam short-circuited, so no later engine (including NCM) was asked.
    assert [engine for engine, _ in events] == ["shazam"]
    assert events[0][1]["song"] == "Song A - Artist"
    # Feed those events through the server callback like the main loop does.
    for engine, kwargs in events:
        server.record_auto_ident_result("1:30", 10.0, engine, [], **kwargs)
    cached, missing = server.cached_ident_results("1:30", 10.0)
    assert cached["shazam"]["song"] == "Song A - Artist"
    assert cached["aha"] is None and cached["acrcloud"] is None
    # Shazam won, so no later phase (including NCM) was reported.
    assert missing == ["ncm", "aha", "acrcloud"]


def test_auto_pass_aha_win_records_shazam_no_match_and_skips_acr(monkeypatch):
    monkeypatch.setattr(
        identifier.shared_utils, "get_optimal_sliding_windows", lambda gap: [(0.0, 10.0)]
    )

    async def fake_shazam(*args, **kwargs):
        raw = kwargs.get("collect_raw")
        if raw is not None:
            raw.append({"title": "Raw", "artist": "Hint", "detail": {}, "candidates": []})
        return None

    async def fake_aha(*args, **kwargs):
        return "Song B - Artist"

    monkeypatch.setattr(identifier, "_identify_with_shazam", fake_shazam)
    monkeypatch.setattr(identifier, "_identify_with_aha", fake_aha)
    events = []

    result = asyncio.run(identifier.identify_song(
        None, None, Path("audio.mp3"), 0.0, 10.0, Path("."),
        target="2:00", on_engine_result=lambda e, h, **kw: events.append((e, h, kw)),
    ))

    assert result == "Song B - Artist"
    assert [e[0] for e in events] == ["shazam", "ncm", "aha"]
    for engine, hits, kwargs in events:
        server.record_auto_ident_result("2:00", 10.0, engine, hits, **kwargs)
    cached, missing = server.cached_ident_results("2:00", 10.0)
    assert cached["shazam"]["song"] is None  # definitive no-match, kept
    assert cached["shazam"]["raw_windows"] == 1
    assert cached["aha"]["song"] == "Song B - Artist"
    assert cached["acrcloud"] is None
    assert missing == ["acrcloud"]


def test_first_click_queries_only_next_engine(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    server.record_auto_ident_result(
        "1:30", 60.0, "shazam", [], song="Song A - Artist", window=1
    )

    payload, job = _start({"ts": "1:30"})

    assert payload["status"] == "ok"
    assert payload["from_cache"] is False
    # Staged pipeline: Shazam is cached, so only AHA is asked this click.
    assert payload["engine"] == "aha"
    assert job["query_engines"] == ["aha"]
    assert job["cached"]["shazam"]["song"] == "Song A - Artist"
    assert "task" in job


def test_all_cached_click_is_instant_and_shows_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    server.record_auto_ident_result("1:30", 60.0, "shazam", [], song="Song A - Artist")
    server.record_auto_ident_result("1:30", 60.0, "aha", [], blocked="rate_limited")
    server.record_auto_ident_result("1:30", 60.0, "acrcloud", [], blocked="quota_exceeded")

    payload, job = _start({"ts": "1:30"})

    assert payload["from_cache"] is True
    assert job["done"] is True and job["from_cache"] is True
    assert job["results"]["shazam"]["song"] == "Song A - Artist"
    assert job["results"]["aha"]["blocked"] == "rate_limited"
    assert job["results"]["acrcloud"]["blocked"] == "quota_exceeded"
    assert "task" not in job  # no ffmpeg, no network calls

    poll = asyncio.run(server.handle_identify_all_job(_FakeRequest(job=payload["job"])))
    body = json.loads(poll.body)
    assert body["from_cache"] is True
    assert body["results"]["aha"]["blocked"] == "rate_limited"


def test_fresh_bypasses_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    monkeypatch.setitem(NCM_CONFIG, 'enabled', True)
    for engine in server.IDENT_ENGINES:
        server.record_auto_ident_result("1:30", 60.0, engine, [], song="Song A")

    payload, job = _start({"ts": "1:30", "fresh": "1"})

    assert payload["from_cache"] is False
    assert set(job["query_engines"]) == set(server.IDENT_ENGINES)
    assert job["from_cache"] is False


def test_gap_change_invalidates_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    server.record_auto_ident_result("1:30", 60.0, "shazam", [], song="Song A")

    cached, missing = server.cached_ident_results("1:30", 90.0)
    assert all(value is None for value in cached.values())
    assert set(missing) == set(server.IDENT_ENGINES)


def test_sweep_merges_kept_and_fresh_results(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    monkeypatch.setattr(
        identifier.shared_utils, "get_optimal_sliding_windows", lambda gap: [(0.0, 10.0)]
    )
    called = []

    async def fake_extract(*args, **kwargs):
        return True

    async def fake_shazam(*args, **kwargs):
        called.append("shazam")
        return "Should not be queried"

    async def fake_aha(*args, **kwargs):
        called.append("aha")
        return "Song B - Artist"

    async def fake_acr(*args, **kwargs):
        called.append("acrcloud")
        return None

    monkeypatch.setattr(identifier, "_extract_audio_segment", fake_extract)
    monkeypatch.setattr(identifier, "_recognize_shazam_snippet", fake_shazam)
    monkeypatch.setattr(identifier, "_recognize_aha_snippet", fake_aha)
    monkeypatch.setattr(identifier, "_recognize_acrcloud_snippet", fake_acr)

    server.record_auto_ident_result(
        "1:30", 60.0, "shazam", [], song="Song A - Artist", window=1
    )
    payload, job = _start({"ts": "1:30"})
    asyncio.run(server._run_identify_all_job(payload["job"], "1:30", {
        "current_sec": 90.0, "gap": 60.0, "audio_path": tmp_path / "audio.mp3",
    }))

    # Cached Shazam is kept, only the next engine (AHA) is asked, and
    # ACRCloud stays untried so the next click advances to it.
    assert called == ["aha"]
    assert job["done"] is True
    assert job["results"]["shazam"]["song"] == "Song A - Artist"
    assert job["results"]["aha"]["song"] == "Song B - Artist"
    assert job["results"]["acrcloud"] is None
    assert job["remaining_engines"] == ["acrcloud"]
    assert server._ident_cache["1:30"]["results"] == job["results"]

    second_payload, second = _start({"ts": "1:30"})
    assert second_payload["engine"] == "acrcloud"
    assert second["query_engines"] == ["acrcloud"]
    assert second["from_cache"] is False

    # The poll payload tells the modal which engine can be tried next.
    poll = asyncio.run(server.handle_identify_all_job(_FakeRequest(job=payload["job"])))
    assert json.loads(poll.body)["remaining_engines"] == ["acrcloud"]


def test_pipeline_starts_with_shazam_when_nothing_is_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")

    payload, job = _start({"ts": "1:30"})
    assert payload["engine"] == "shazam"
    assert job["query_engines"] == ["shazam"]


def _status_payload():
    """Call /status with a fake request and return its JSON payload."""
    resp = asyncio.run(server.handle_status(_FakeRequest()))
    return json.loads(resp.body)


def test_auto_aha_rate_limit_raises_a_toast_alert():
    server.record_auto_ident_result("1:30", 60.0, "aha", [], blocked="rate_limited")
    server.record_auto_ident_result("2:00", 60.0, "aha", [], blocked="rate_limited")

    # No dedupe: every blocked auto-pass report queues its own alert.
    assert len(server.state.ident_alerts) == 2
    first = server.state.ident_alerts[0]
    assert first["engine"] == "aha" and first["blocked"] == "rate_limited"
    assert first["ts"] == "1:30" and "429" in first["msg"]
    assert first["color"] == "#e65100"


def test_auto_acrcloud_quota_raises_a_toast_alert():
    server.record_auto_ident_result("1:30", 60.0, "acrcloud", [], blocked="quota_exceeded")

    assert len(server.state.ident_alerts) == 1
    alert = server.state.ident_alerts[0]
    assert alert["engine"] == "acrcloud" and alert["blocked"] == "quota_exceeded"
    assert "3003" in alert["msg"]
    assert alert["color"] == "#c62828"


def test_status_returns_and_drains_alerts():
    server.record_auto_ident_result("1:30", 60.0, "aha", [], blocked="rate_limited")

    first = _status_payload()
    assert len(first["ident_alerts"]) == 1
    assert first["ident_alerts"][0]["engine"] == "aha"

    # Drained on send: the same warning is never toasted twice.
    assert _status_payload()["ident_alerts"] == []
    assert server.state.ident_alerts == []


def test_aha_cooldown_skips_phase_without_requests_or_toast(monkeypatch):
    monkeypatch.setattr(
        identifier.shared_utils, "get_optimal_sliding_windows", lambda gap: [(0.0, 10.0)]
    )

    async def fake_shazam(*args, **kwargs):
        return None

    async def fake_acr(*args, **kwargs):
        return None

    calls = []

    async def fake_aha(*args, **kwargs):
        calls.append("aha")
        raise AssertionError("AHA must not be called during cooldown")

    monkeypatch.setattr(identifier, "_identify_with_shazam", fake_shazam)
    monkeypatch.setattr(identifier, "_identify_with_aha", fake_aha)
    monkeypatch.setattr(identifier, "_identify_with_acrcloud", fake_acr)

    aha_api.mark_rate_limited()
    events = []
    result = asyncio.run(identifier.identify_song(
        None, None, Path("audio.mp3"), 0.0, 10.0, Path("."),
        target="1:30", on_engine_result=lambda e, h, **kw: events.append((e, kw)),
    ))

    assert result == "Unidentified"
    assert calls == []
    aha_events = [kw for engine, kw in events if engine == "aha"]
    assert aha_events and aha_events[0]["blocked"] == "cooldown"

    # Cooldown fills the cache slot but must not raise a duplicate toast.
    for engine, kw in events:
        server.record_auto_ident_result("1:30", 10.0, engine, [], **kw)
    assert server.state.ident_alerts == []
    cached, missing = server.cached_ident_results("1:30", 10.0)
    assert cached["aha"]["blocked"] == "cooldown"
    assert "aha" not in missing


def test_aha_recognize_fast_exits_during_cooldown(monkeypatch):
    aha_api.mark_rate_limited()

    def boom(*args, **kwargs):
        raise AssertionError("no HTTP allowed during cooldown")

    monkeypatch.setattr(aha_api, "_post_sync", boom)
    with pytest.raises(aha_api.AhaRateLimitedError):
        asyncio.run(aha_api.recognize("does-not-matter.mp3"))


def test_fresh_scan_clears_aha_cooldown(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")

    async def fake_job(job_id, ts, prep):
        pass

    monkeypatch.setattr(server, "_run_identify_all_job", fake_job)
    aha_api.mark_rate_limited()
    assert aha_api.rate_limited() is True

    resp = asyncio.run(server.handle_identify_all_start(_FakeRequest(ts="1:30", fresh="1")))
    assert json.loads(resp.body)["status"] == "ok"
    assert aha_api.rate_limited() is False


def test_start_returns_busy_while_a_sweep_is_running(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    server.record_auto_ident_result("1:30", 60.0, "shazam", [], song="Song A")
    server.state.ident_busy = True

    resp = asyncio.run(server.handle_identify_all_start(_FakeRequest(ts="1:30")))
    body = json.loads(resp.body)
    assert body["status"] == "busy"
    assert "running" in body["msg"]


def test_cancel_signals_stop_event():
    event = threading.Event()
    job = {"stop_event": event, "task": None, "done": False, "cancelled": False}
    server._identify_jobs["canceltest"] = job

    resp = asyncio.run(server.handle_identify_all_cancel(_FakeRequest(job="canceltest")))
    assert json.loads(resp.body)["status"] == "ok"
    assert event.is_set() is True
    assert job["cancelled"] is True


def test_stop_event_aborts_aha_ladder_without_warmup_get(monkeypatch, tmp_path):
    snippet = tmp_path / "s.mp3"
    snippet.write_bytes(b"fake-audio")
    stop = threading.Event()

    class _FakeResponse:
        status_code = 429
        headers = {}

    class _FakeSession:
        def __init__(self, impersonate=None):
            self.gets = 0
            self.posts = 0

        def get(self, *args, **kwargs):
            self.gets += 1
            raise AssertionError("per-call warm-up GET must be gone")

        def post(self, *args, **kwargs):
            self.posts += 1
            stop.set()  # simulate cancel arriving with the first 429
            return _FakeResponse()

        def close(self):
            pass

    sessions = []

    def session_factory(**kwargs):
        s = _FakeSession(**kwargs)
        sessions.append(s)
        return s

    monkeypatch.setattr(aha_api.cf_requests, "Session", session_factory)

    with pytest.raises(aha_api.AhaCancelledError):
        asyncio.run(asyncio.to_thread(
            aha_api._post_sync, "audio/mpeg", "recording.mp3", str(snippet),
            "https://example.test/identify", 30, stop,
        ))

    assert sessions[0].posts == 1  # aborted before a second POST
    assert sessions[0].gets == 0


def test_legacy_identify_routes_removed():
    app = server.create_app()
    paths = {
        getattr(route.resource, "canonical", None)
        for route in app.router.routes()
    }
    assert "/acr_identify" not in paths
    assert "/aha_identify" not in paths
    assert "/identify_all" not in paths
    assert "/identify_all_start" in paths


def test_auto_pass_records_engine_as_row_source():
    server.record_auto_ident_result("1:30", 60.0, "aha", [], song="Song A - Artist", window=1)
    assert server.state.row_sources["1:30"] == "aha"

    # Blocked/no-match phases never claim a row's provenance.
    server.state.row_sources.clear()
    server.record_auto_ident_result("2:00", 60.0, "aha", [], blocked="rate_limited")
    server.record_auto_ident_result("2:00", 60.0, "acrcloud", [], blocked="quota_exceeded")
    assert "2:00" not in server.state.row_sources


def test_results_file_includes_engine_sources(tmp_path):
    results = tmp_path / "results.txt"
    results.write_text("1:30 Song A\n", encoding="utf-8")
    old_path = server.state.results_file_path
    server.state.results_file_path = str(results)
    try:
        server.state.row_sources["1:30"] = "shazam"
        body = json.loads(asyncio.run(server.handle_results_file(_FakeRequest())).body)
        assert body["lines"] == ["1:30 Song A"]
        assert body["sources"] == {"1:30": "shazam"}
    finally:
        server.state.results_file_path = old_path


def test_update_result_records_and_clears_engine_source(tmp_path):
    results = tmp_path / "results.txt"
    results.write_text("1:30 Old Song\n", encoding="utf-8")
    old_path = server.state.results_file_path
    server.state.results_file_path = str(results)
    try:
        body = json.loads(asyncio.run(server.handle_update_result(_FakeRequest(
            ts="1:30", song="New Song", old_song="Old Song", source="acrcloud",
        ))).body)
        assert body["replaced"] is True
        assert server.state.row_sources["1:30"] == "acrcloud"

        # Manual edit without an explicit source clears the claim.
        asyncio.run(server.handle_update_result(_FakeRequest(
            ts="1:30", song="Manual Song", old_song="New Song",
        )))
        assert "1:30" not in server.state.row_sources
    finally:
        server.state.results_file_path = old_path


def test_auto_ncm_cooldown_raises_one_toast_and_fills_slot():
    server.record_auto_ident_result("1:30", 60.0, "ncm", [], blocked="cooldown")

    assert len(server.state.ident_alerts) == 1
    alert = server.state.ident_alerts[0]
    assert alert["engine"] == "ncm" and alert["blocked"] == "cooldown"
    assert "NetEase" in alert["msg"]

    cached, missing = server.cached_ident_results("1:30", 60.0)
    assert cached["ncm"]["blocked"] == "cooldown"
    assert "ncm" not in missing


def test_pipeline_order_includes_ncm_after_shazam(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    monkeypatch.setitem(NCM_CONFIG, 'enabled', True)

    assert server.IDENT_ENGINES == ("shazam", "ncm", "aha", "acrcloud")

    first, _ = _start({"ts": "1:30"})
    assert first["engine"] == "shazam"
    server.release_ident_slot()

    server.record_auto_ident_result("1:30", 60.0, "shazam", [], song="Song A")
    second, job = _start({"ts": "1:30"})
    assert second["engine"] == "ncm"
    assert job["query_engines"] == ["ncm"]
    server.release_ident_slot()


def test_fresh_scan_clears_ncm_cooldown(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")

    async def fake_job(job_id, ts, prep):
        pass

    monkeypatch.setattr(server, "_run_identify_all_job", fake_job)
    ncm_api.mark_cooldown("test", seconds=600)
    assert ncm_api.rate_limited() is True

    resp = asyncio.run(server.handle_identify_all_start(_FakeRequest(ts="1:30", fresh="1")))
    assert json.loads(resp.body)["status"] == "ok"
    assert ncm_api.rate_limited() is False
