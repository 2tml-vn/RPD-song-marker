"""Tests for the /open_editor button handler.

    python -m pytest test_open_editor.py

All launches are mocked; no editor is actually started.
"""
import asyncio
from unittest.mock import patch

import pytest

import server
from config import runtime

BILI_ID = "BV1sDn368EUT"
YT_ID = "dQw4w9WgXcQ"


@pytest.fixture
def session(tmp_path, monkeypatch):
    results = tmp_path / "results.txt"
    results.write_text("0:41 Song - Artist\n", encoding="utf-8")
    editor = tmp_path / "editor.exe"
    editor.touch()
    monkeypatch.setattr(server.state, "results_file_path", str(results))
    monkeypatch.setattr(server, "EDITOR_PATH", str(editor))
    monkeypatch.setattr(runtime, "VIDEO_ID", YT_ID)
    return tmp_path, results


def _open_editor():
    return asyncio.run(server.handle_open_editor(None))


def test_youtube_opens_only_results(session):
    _, results = session
    with patch.object(server.subprocess, "Popen") as popen:
        resp = _open_editor()
    assert resp.status == 200
    popen.assert_called_once_with([server.EDITOR_PATH, str(results)])


def test_bilibili_opens_raw_and_derived_files(session, monkeypatch):
    tmp_path, results = session
    derived = tmp_path / "bilibili_results.txt"
    derived.write_text("00:00 start\n00:41 Song - Artist\n", encoding="utf-8")
    monkeypatch.setattr(runtime, "VIDEO_ID", BILI_ID)

    with patch.object(server.subprocess, "Popen") as popen:
        _open_editor()

    assert popen.call_count == 2
    assert popen.call_args_list[0].args[0] == [server.EDITOR_PATH, str(results)]
    assert popen.call_args_list[1].args[0] == [server.EDITOR_PATH, str(derived)]


def test_bilibili_without_derived_file_opens_only_results(session, monkeypatch):
    _, results = session
    monkeypatch.setattr(runtime, "VIDEO_ID", BILI_ID)

    with patch.object(server.subprocess, "Popen") as popen:
        _open_editor()

    popen.assert_called_once_with([server.EDITOR_PATH, str(results)])


def test_notepad_fallback_launches_each_file(tmp_path, monkeypatch):
    results = tmp_path / "results.txt"
    results.write_text("0:41 Song\n", encoding="utf-8")
    derived = tmp_path / "bilibili_results.txt"
    derived.write_text("00:00 start\n", encoding="utf-8")
    monkeypatch.setattr(server.state, "results_file_path", str(results))
    monkeypatch.setattr(server, "EDITOR_PATH", str(tmp_path / "missing.exe"))
    monkeypatch.setattr(runtime, "VIDEO_ID", BILI_ID)

    with patch.object(server.subprocess, "Popen") as popen:
        _open_editor()

    assert popen.call_count == 2
    commands = [c.args[0] for c in popen.call_args_list]
    assert all(f'start notepad++ "{p}"' == cmd
               for cmd, p in zip(commands, (results, derived)))
    assert all(c.kwargs.get("shell") is True for c in popen.call_args_list)
