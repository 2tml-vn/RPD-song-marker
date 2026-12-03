"""Tests for the NetEase (ncmrecognize) engine."""
import asyncio
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

import identifier
import ncm_api
import server
from config import NCM_CONFIG

_SONG = {
    "name": "焦燥アンドロイド",
    "id": 2037937800,
    "alias": ["Syousou Android"],
    "artists": [{"name": "VALIS", "id": 54100091}],
    "album": {"name": "流転ファンタジア（深脊界 ver.）", "id": 163380126},
    "duration": 176757,
}

# Shape of the output produced by `ncmrecognize my_clip.mp3`: a diagnostic
# line followed by the NetEase JSON. startTime is present but must be ignored.
SAMPLE_STDOUT = "fingerprint: 16.000s audio, form duration 15s (truncate)\n" + json.dumps(
    {
        "data": {
            "type": 1,
            "queryId": "d065f2b5-f569-4fe1-9ebe-e51b2b1f7942",
            "result": [{"startTime": 19980, "song": _SONG}],
        },
        "code": 200,
        "message": "",
    },
    ensure_ascii=False,
)


@pytest.fixture(autouse=True)
def reset_ncm_state(monkeypatch, tmp_path):
    ncm_api.clear_cooldown()
    monkeypatch.setattr(ncm_api, "_last_call", 0.0)
    monkeypatch.setattr(ncm_api, "_cache_loaded", False)
    with ncm_api._cache_lock:
        ncm_api._cache.clear()
    monkeypatch.setitem(NCM_CONFIG, "cache_file", tmp_path / "ncm_cache.json")
    monkeypatch.setitem(NCM_CONFIG, "min_interval", 0.0)
    monkeypatch.setitem(NCM_CONFIG, "max_interval", 0.0)
    monkeypatch.setitem(NCM_CONFIG, "enabled", True)
    yield
    ncm_api.clear_cooldown()


def test_parse_sample_output_ignores_diagnostic_and_start_time():
    result = ncm_api.parse_response(SAMPLE_STDOUT)

    assert result["title"] == "焦燥アンドロイド"
    assert result["artist"] == "VALIS"
    assert result["en_title"] == "Syousou Android"
    assert result["detail"]["track_id"] == 2037937800
    assert result["detail"]["album"] == _SONG["album"]["name"]
    assert result["candidates"][0]["title"] == _SONG["name"]
    assert result["status"]["code"] == 200
    assert "play_offset_ms" not in result["detail"]
    assert "startTime" not in result


def test_parse_no_result_and_bad_fingerprint_are_plain_no_matches():
    assert ncm_api.parse_response(json.dumps({"code": 200, "data": {"result": []}})) is None
    assert ncm_api.parse_response(json.dumps({"code": 400, "message": "illegal request"})) is None
    assert ncm_api.rate_limited() is False


def test_risk_control_code_460_starts_cooldown():
    with pytest.raises(ncm_api.NcmThrottledError) as exc:
        ncm_api.parse_response(json.dumps({"code": -460, "message": "cheating"}))

    assert exc.value.code == -460
    assert ncm_api.rate_limited() is True


def test_empty_response_starts_cooldown():
    with pytest.raises(ncm_api.NcmThrottledError):
        ncm_api.parse_response("")

    assert ncm_api.rate_limited() is True


def test_unparseable_nonempty_output_is_a_plain_no_match():
    # The CLI may print a human-readable "no result" line; that must not
    # trigger a ten-minute NetEase cooldown.
    assert ncm_api.parse_response("fingerprint: 15.000s audio\nno result found") is None
    assert ncm_api.rate_limited() is False


def test_subprocess_decodes_stdout_as_utf8(tmp_path):
    captured = {}

    class _Proc:
        stdout = SAMPLE_STDOUT
        stderr = ""
        returncode = 0

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return _Proc()

    snippet = tmp_path / "clip.wav"
    snippet.write_bytes(b"fake-audio")
    original = ncm_api.subprocess.run
    ncm_api.subprocess.run = fake_run
    try:
        result = asyncio.run(ncm_api.recognize(str(snippet)))
    finally:
        ncm_api.subprocess.run = original

    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"
    assert "text" not in captured
    assert result["title"] == "焦燥アンドロイド"


def test_recognize_uses_persistent_cache(monkeypatch, tmp_path):
    snippet = tmp_path / "clip.wav"
    snippet.write_bytes(b"fake-audio")
    calls = []

    class _Proc:
        stdout = SAMPLE_STDOUT
        stderr = ""
        returncode = 0

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _Proc()

    monkeypatch.setattr(ncm_api.subprocess, "run", fake_run)

    first = asyncio.run(ncm_api.recognize(str(snippet)))
    second = asyncio.run(ncm_api.recognize(str(snippet)))

    assert first == second
    assert first["title"] == _SONG["name"]
    assert len(calls) == 1  # second call answered from cache
    assert (tmp_path / "ncm_cache.json").exists()


def test_recognize_fast_exits_during_cooldown(monkeypatch, tmp_path):
    snippet = tmp_path / "clip.wav"
    snippet.write_bytes(b"fake-audio")

    def boom(*args, **kwargs):
        raise AssertionError("no CLI call allowed during cooldown")

    monkeypatch.setattr(ncm_api.subprocess, "run", boom)
    ncm_api.mark_cooldown("test", seconds=600)

    with pytest.raises(ncm_api.NcmThrottledError):
        asyncio.run(ncm_api.recognize(str(snippet)))


def test_cli_timeout_is_no_match_without_cooldown(monkeypatch, tmp_path):
    snippet = tmp_path / "clip.wav"
    snippet.write_bytes(b"fake-audio")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 60))

    monkeypatch.setattr(ncm_api.subprocess, "run", timeout)

    assert asyncio.run(ncm_api.recognize(str(snippet))) is None
    assert ncm_api.rate_limited() is False


def test_empty_stdout_with_cli_error_is_no_match_without_cooldown(monkeypatch, tmp_path):
    snippet = tmp_path / "clip.wav"
    snippet.write_bytes(b"fake-audio")

    class _Proc:
        stdout = ""
        stderr = "unsupported audio format"
        returncode = 2

    monkeypatch.setattr(ncm_api.subprocess, "run", lambda *a, **k: _Proc())

    assert asyncio.run(ncm_api.recognize(str(snippet))) is None
    assert ncm_api.rate_limited() is False


def test_stop_event_aborts_pacing(monkeypatch, tmp_path):
    monkeypatch.setitem(NCM_CONFIG, "min_interval", 60.0)
    monkeypatch.setitem(NCM_CONFIG, "max_interval", 61.0)
    monkeypatch.setattr(ncm_api, "_last_call", time.monotonic())
    snippet = tmp_path / "clip.wav"
    snippet.write_bytes(b"fake-audio")
    stop = threading.Event()
    stop.set()

    with pytest.raises(ncm_api.NcmCancelledError):
        asyncio.run(ncm_api.recognize(str(snippet), stop_event=stop))


def test_recognize_snippet_passes_alias_as_en_hint(monkeypatch):
    async def fake_recognize(*args, **kwargs):
        return ncm_api.parse_response(SAMPLE_STDOUT)

    seen = {}

    async def fake_resolve(title, artist, track_id, shazam_en, en_hint=None):
        seen.update(title=title, artist=artist, en_hint=en_hint)
        return "焦燥アンドロイド (Syousou Android) - VALIS"

    monkeypatch.setattr(ncm_api, "recognize", fake_recognize)
    monkeypatch.setattr(identifier, "resolve_song_name", fake_resolve)

    result = asyncio.run(identifier._recognize_ncm_snippet(None, Path("clip.wav")))

    assert result == "焦燥アンドロイド (Syousou Android) - VALIS"
    assert seen == {
        "title": "焦燥アンドロイド",
        "artist": "VALIS",
        "en_hint": "Syousou Android",
    }


def test_auto_pass_skips_ncm_during_cooldown(monkeypatch):
    monkeypatch.setattr(
        identifier.shared_utils, "get_optimal_sliding_windows", lambda gap: [(0.0, 10.0)]
    )

    async def fake_shazam(*args, **kwargs):
        return None

    async def fake_aha(*args, **kwargs):
        return "AHA Song - Artist"

    monkeypatch.setattr(identifier, "_identify_with_shazam", fake_shazam)
    monkeypatch.setattr(identifier, "_identify_with_aha", fake_aha)

    ncm_api.mark_cooldown("test", seconds=600)
    events = []
    result = asyncio.run(identifier.identify_song(
        None, None, Path("audio.mp3"), 0.0, 10.0, Path("."),
        target="1:30", on_engine_result=lambda e, h, **kw: events.append((e, kw)),
    ))

    assert result == "AHA Song - Artist"
    assert [e for e, _ in events] == ["shazam", "ncm", "aha"]
    assert events[1][1]["blocked"] == "cooldown"


def test_sweep_falls_back_when_ncm_signals_throttle(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_find_audio_file", lambda: tmp_path / "audio.mp3")
    monkeypatch.setattr(
        identifier.shared_utils, "get_optimal_sliding_windows", lambda gap: [(0.0, 10.0)]
    )

    async def fake_extract(*args, **kwargs):
        return True

    async def fake_ncm(*args, **kwargs):
        raise ncm_api.NcmThrottledError("risk control", code=-460)

    async def fake_aha(*args, **kwargs):
        return "AHA Song - Artist"

    monkeypatch.setattr(identifier, "_extract_audio_segment", fake_extract)
    monkeypatch.setattr(identifier, "_recognize_ncm_snippet", fake_ncm)
    monkeypatch.setattr(identifier, "_recognize_aha_snippet", fake_aha)

    server._ident_cache.clear()
    server._identify_jobs.clear()
    server.state.ident_busy = False
    try:
        payload, job = _start_sweep(tmp_path)
        job["query_engines"] = ["ncm", "aha"]
        asyncio.run(server._run_identify_all_job(payload["job"], "1:30", {
            "current_sec": 90.0, "gap": 60.0, "audio_path": tmp_path / "audio.mp3",
        }))

        assert job["engines"]["ncm"]["status"] == "cooldown"
        assert job["engines"]["aha"]["status"] == "matched"
        assert job["results"]["aha"]["song"] == "AHA Song - Artist"
        assert ncm_api.rate_limited() is True
    finally:
        server.release_ident_slot()


def _start_sweep(tmp_path):
    """Start a job for a row and return (payload, job)."""
    resp = asyncio.run(server.handle_identify_all_start(
        type("Req", (), {"query": {"ts": "1:30"}})()
    ))
    payload = json.loads(resp.body)
    return payload, server._identify_jobs[payload["job"]]
