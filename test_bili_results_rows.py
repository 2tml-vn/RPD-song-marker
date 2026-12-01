"""Bilibili results.txt conventions: '-' rows, 0:00 start, short-gap report.

    python -m pytest test_bili_results_rows.py

All tests are offline; network metadata is never fetched here.
"""
import asyncio
import json
import os

import pytest

import server
from config import runtime


@pytest.fixture
def bili_session(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "VIDEO_ID", "BV1sDn368EUT")
    monkeypatch.setattr(server.state, "results_file_path",
                        str(tmp_path / "results.txt"))
    old = (
        dict(server.state.results),
        dict(server.state.results_keys),
        set(server.state.flagged_ts),
    )
    server.state.results = {}
    server.state.results_keys = {}
    server.state.flagged_ts.clear()
    yield tmp_path
    server.state.results, server.state.results_keys, server.state.flagged_ts = (
        old[0], old[1], old[2])


class _FakeRequest:
    def __init__(self, query):
        self.query = query


def test_empty_rows_render_as_dash():
    rows = {"0:00": "Unidentified", "1:00": "", "2:00": None}
    assert server.format_results_lines(rows, set(), True) == [
        "0:00 -\n", "1:00 -\n", "2:00 -\n",
    ]


def test_non_bilibili_rows_are_unchanged():
    rows = {"0:00": "Unidentified", "1:00": ""}
    assert server.format_results_lines(rows, set(), False) == [
        "0:00 \n", "1:00 \n",
    ]


def test_flag_marker_survives_dash_row():
    assert server.format_results_lines(
        {"0:00": "Unidentified"}, {"0:00"}, True) == ["0:00 - 🚩\n"]


def test_start_line_added_at_ten_seconds():
    assert server.format_results_lines(
        {"0:10": "Song - Artist"}, set(), True) == [
            "0:00 start\n", "0:10 Song - Artist\n",
        ]


def test_first_row_under_ten_seconds_is_moved_to_zero():
    results = {"0:05": "Song - Artist", "1:00": "Other - Artist"}
    keys = {"0:05": "song-key"}
    flags = {"0:05"}
    changed = server.normalize_bilibili_first_row(results, keys, flags)
    assert changed == ("0:05", "0:00")
    assert results == {"0:00": "Song - Artist", "1:00": "Other - Artist"}
    assert keys == {"0:00": "song-key"}
    assert flags == {"0:00"}
    assert server.format_results_lines(results, flags, True) == [
        "0:00 Song - Artist 🚩\n", "1:00 Other - Artist\n",
    ]


def test_exactly_ten_seconds_is_not_adjusted():
    results = {"0:10": "Song - Artist"}
    assert server.normalize_bilibili_first_row(results, {}, set()) is None
    assert results == {"0:10": "Song - Artist"}


def test_to_results_file_text_bilibili():
    assert server.to_results_file_text("Unidentified", True) == "-"
    assert server.to_results_file_text("", True) == "-"
    assert server.to_results_file_text(None, True) == "-"
    assert server.to_results_file_text("Song - Artist", True) == "Song - Artist"
    assert server.to_results_file_text("Unidentified") == ""


def test_resume_does_not_adopt_dash_or_synthetic_start(bili_session):
    progress = bili_session / "progress.json"
    results = bili_session / "results.txt"
    progress.write_text("{}", encoding="utf-8")
    results.write_text(
        "0:00 start\n0:41 -\n0:50 Song - Artist\n", encoding="utf-8")
    old = os.stat(progress).st_atime
    os.utime(progress, (old, old))
    os.utime(results, (old + 10, old + 10))
    server.state.results = {"0:41": "Unidentified"}
    assert server.merge_results_txt(progress, results) == 1
    assert server.state.results == {
        "0:41": "Unidentified", "0:50": "Song - Artist",
    }


def test_cleared_row_writes_dash(bili_session):
    path = bili_session / "results.txt"
    path.write_text("0:41 Song - Artist\n", encoding="utf-8")
    server.state.results = {"0:41": "Song - Artist"}
    resp = asyncio.run(server.handle_update_result(
        _FakeRequest({"ts": "0:41", "song": ""})))
    assert json.loads(resp.text)["status"] == "ok"
    assert path.read_text(encoding="utf-8") == "0:41 -\n"
    assert server.state.results["0:41"] == ""


def test_short_gap_block_lists_only_gaps_under_ten_seconds():
    block = server.format_short_gap_block(
        ["0:00", "0:05", "0:20", "0:29", "0:30", "1:30"])
    assert block == (
        "\nShort gaps (<10s):\n"
        "GAP 0:00 -> 0:05 (5s)\n"
        "GAP 0:20 -> 0:29 (9s)\n"
        "GAP 0:29 -> 0:30 (1s)\n"
    )
    assert server.format_short_gap_block(["0:00", "0:40"]) == ""


def test_append_short_gap_report_is_refreshable(bili_session):
    path = bili_session / "results.txt"
    rows = "0:00 start\n0:41 -\n0:48 Song - Artist\n"
    path.write_text(rows, encoding="utf-8")
    assert server.append_short_gap_report(path, ["0:41", "0:48"])
    assert path.read_text(encoding="utf-8") == rows + (
        "\nShort gaps (<10s):\nGAP 0:41 -> 0:48 (7s)\n")
    assert not server.append_short_gap_report(path, ["0:41", "0:48"])
    # No short gaps left: the whole block is removed, not left stale.
    assert server.append_short_gap_report(path, ["0:41", "1:00"])
    assert path.read_text(encoding="utf-8") == rows


def test_panel_edit_keeps_header_and_gap_block_in_place(bili_session):
    path = bili_session / "results.txt"
    original = (
        "Title\n"
        "Original Bilibili Video: bilibili.com/video/BV1sDn368EUT\n"
        "Original Uploader: 世界线-蒂娜酱\n"
        "Original Date Uploaded: 2026-10-18\n"
        "~~~\n"
        "0:00 start\n"
        "0:41 -\n"
        "0:48 Song - Artist\n"
        "\n"
        "Short gaps (<10s):\n"
        "GAP 0:41 -> 0:48 (7s)\n"
    )
    path.write_text(original, encoding="utf-8")
    assert server.update_results_line(path, "2:00", "New - Artist")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("Title\nOriginal Bilibili Video:")
    assert text.index("~~~\n") < text.index("0:00 start")
    assert text.index("0:41 -\n") < text.index("0:48 Song - Artist")
    assert text.index("0:48 Song - Artist") < text.index("2:00 New - Artist")
    assert text.endswith("\nShort gaps (<10s):\nGAP 0:41 -> 0:48 (7s)\n")


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)
