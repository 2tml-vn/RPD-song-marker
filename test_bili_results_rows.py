"""Tests for the derived bilibili_results.txt and the raw results.txt split.

    python -m pytest test_bili_results_rows.py

All tests are offline; network metadata is patched.
"""
import asyncio
import json
from unittest.mock import patch

import pytest

import audio_utils
import bili_results
import server
from config import runtime

META = {
    "url": "bilibili.com/video/BV1sDn368EUT",
    "uploader": "世界线-蒂娜酱",
    "date": "2026-10-18",
    "title": "【第25届成都世界线动漫展】随机宅舞·Day2 LOVELIVE专场",
}
HEADER = (
    META["title"] + "\n"
    "Original Bilibili Video: bilibili.com/video/BV1sDn368EUT\n"
    "Original Uploader: 世界线-蒂娜酱\n"
    "Original Date Uploaded: 2026-10-18\n"
    "~~~\n"
)


@pytest.fixture
def bili_session(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "VIDEO_ID", "BV1sDn368EUT")
    monkeypatch.setattr(server.state, "results_file_path",
                        str(tmp_path / "results.txt"))
    monkeypatch.setattr(server.state, "video_duration", 120.0)
    old = (dict(server.state.results), dict(server.state.results_keys),
           set(server.state.flagged_ts))
    server.state.results = {}
    server.state.results_keys = {}
    server.state.flagged_ts.clear()
    yield tmp_path
    server.state.results, server.state.results_keys, server.state.flagged_ts = old


class _FakeRequest:
    def __init__(self, query):
        self.query = query


def test_marks_in_first_ten_seconds_collapse_to_zero():
    assert bili_results.adjusted_timestamps(
        ["0:00", "0:05", "0:20"], 120.0) == [
            ("0:00", "0:00"), ("0:20", "0:20"),
        ]
    # The override may exceed the 3s cap.
    assert bili_results.adjusted_timestamps(
        ["0:09", "0:30"], 120.0) == [
            ("0:09", "0:00"), ("0:30", "0:30"),
        ]


def test_exact_ten_seconds_is_fine():
    assert bili_results.adjusted_timestamps(
        ["0:10", "0:20"], 120.0) == [
            ("0:10", "0:10"), ("0:20", "0:20"),
        ]


def test_mark_moves_earlier_only_up_to_three_seconds():
    # A 7s gap needs exactly a 3s rewind, so it is fully fixable.
    assert bili_results.adjusted_timestamps(
        ["0:41", "0:48"], 120.0) == [
            ("0:41", "0:38"), ("0:48", "0:48"),
        ]
    # A 6s gap would need 4s: capped at 3s, the short gap is kept best-effort.
    assert bili_results.adjusted_timestamps(
        ["0:41", "0:47"], 120.0) == [
            ("0:41", "0:38"), ("0:47", "0:47"),
        ]


def test_cascade_shifts_earlier_marks_too():
    assert bili_results.adjusted_timestamps(
        ["1:00", "1:19", "1:28", "1:36"], 120.0) == [
            ("1:00", "1:00"), ("1:19", "1:16"),
            ("1:28", "1:26"), ("1:36", "1:36"),
        ]


def test_last_mark_leaves_ten_seconds_before_video_end():
    assert bili_results.adjusted_timestamps(
        ["0:00", "1:53"], 120.0) == [
            ("0:00", "0:00"), ("1:53", "1:50"),
        ]


def test_derived_rows_use_dash_and_keep_flags():
    rows = bili_results.format_bilibili_rows(
        {"0:41": "Unidentified", "0:48": ""},
        {"0:48"},
        [("0:41", "0:36"), ("0:48", "0:48")],
    )
    assert rows == ["0:00 start\n", "0:36 -\n", "0:48 - 🚩\n"]


def test_raw_results_stay_untouched(bili_session):
    raw = "0:41 \n0:48 Song - Artist\n"
    (bili_session / "results.txt").write_text(raw, encoding="utf-8")
    server.state.results = {"0:41": "Unidentified", "0:48": "Song - Artist"}
    with patch.object(audio_utils, "get_bilibili_video_meta", return_value=META):
        result = server.refresh_bilibili_results()
    assert result["ok"]
    assert (bili_session / "results.txt").read_text(encoding="utf-8") == raw
    derived = (bili_session / "bilibili_results.txt").read_text(encoding="utf-8")
    assert derived == HEADER + "0:00 start\n0:38 -\n0:48 Song - Artist\n"
    assert "Short gaps" not in derived


def test_panel_clear_writes_blank_raw_and_dash_in_derived(bili_session):
    path = bili_session / "results.txt"
    path.write_text("0:41 Song - Artist\n", encoding="utf-8")
    server.state.results = {"0:41": "Song - Artist"}
    with patch.object(audio_utils, "get_bilibili_video_meta", return_value=META):
        resp = asyncio.run(server.handle_update_result(
            _FakeRequest({"ts": "0:41", "song": ""})))
    assert json.loads(resp.text)["status"] == "ok"
    assert path.read_text(encoding="utf-8") == "0:41 \n"
    assert (bili_session / "bilibili_results.txt").read_text(encoding="utf-8") == (
        HEADER + "0:00 start\n0:41 -\n")


def test_non_bilibili_session_has_no_derived_file(bili_session, monkeypatch):
    monkeypatch.setattr(runtime, "VIDEO_ID", "dQw4w9WgXcQ")
    result = server.refresh_bilibili_results()
    assert not result["ok"]
    assert not (bili_session / "bilibili_results.txt").exists()


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)
