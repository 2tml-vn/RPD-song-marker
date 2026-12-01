"""Tests for the Bilibili source block written at the top of results.txt.

    python -m pytest test_bili_source_footer.py

The view API is mocked; no network access is needed.
"""

import datetime
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import audio_utils


TITLE = "【重庆随机宅舞】LoveLive!&PJSK专场 2026.11.28 星汇两江艺术商业中心"
UPLOADER = "方方_fangfang22"
PUBDATE = int(datetime.datetime(
    2026, 11, 29, 12, 0,
    tzinfo=datetime.timezone(datetime.timedelta(hours=8)),
).timestamp())

VIEW_JSON = {
    "code": 0,
    "data": {
        "title": "【重庆随机宅舞】LoveLive!&amp;PJSK专场 2026.11.28 星汇两江艺术商业中心",
        "owner": {"name": UPLOADER},
        "pubdate": PUBDATE,
    },
}

EXPECTED_FOOTER = (
    TITLE + "\n"
    "Original Bilibili Video: bilibili.com/video/BV1VS1gzUEgx\n"
    "Original Uploader: 方方_fangfang22\n"
    "Original Date Uploaded: 2026-11-29\n"
    "~~~\n"
)


class _FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class TestBilibiliSourceFooter(unittest.TestCase):

    def test_meta_from_multipart_key(self):
        with patch.object(audio_utils, "_bili_open",
                          return_value=_FakeResponse(VIEW_JSON)) as mocked:
            meta = audio_utils.get_bilibili_video_meta("BV1VS1gzUEgx_p2")
        self.assertEqual(meta, {
            "url": "bilibili.com/video/BV1VS1gzUEgx",
            "uploader": UPLOADER,
            "date": "2026-11-29",
            "title": TITLE,
        })
        self.assertIn("bvid=BV1VS1gzUEgx", mocked.call_args.args[0])
        self.assertNotIn("p=2", mocked.call_args.args[0])
        # Bilibili's view API requires an anonymous visitor cookie.
        headers = mocked.call_args.kwargs["extra_headers"]
        self.assertIn("buvid3=", headers["Cookie"])
        self.assertTrue(headers["Cookie"].endswith("infoc"))
        self.assertEqual(headers["Referer"],
                         "https://www.bilibili.com/video/BV1VS1gzUEgx")

    def test_412_retries_with_fresh_cookie(self):
        url = "https://api.bilibili.com/x/web-interface/view?bvid=BV1VS1gzUEgx"
        http_412 = urllib.error.HTTPError(
            url, 412, "Precondition Failed", None, None)
        with patch.object(audio_utils, "_bili_open",
                          side_effect=[http_412,
                                       _FakeResponse(VIEW_JSON)]) as mocked:
            meta = audio_utils.get_bilibili_video_meta("BV1VS1gzUEgx")
        self.assertEqual(meta["title"], TITLE)
        self.assertEqual(mocked.call_count, 2)
        cookies = [c.kwargs["extra_headers"]["Cookie"]
                   for c in mocked.call_args_list]
        self.assertNotEqual(cookies[0], cookies[1],
                            "retry must use a fresh buvid3 cookie")

    def test_footer_format_matches_example(self):
        meta = {
            "url": "bilibili.com/video/BV1VS1gzUEgx",
            "uploader": UPLOADER,
            "date": "2026-11-29",
            "title": TITLE,
        }
        self.assertEqual(audio_utils.format_bilibili_source_footer(meta),
                         EXPECTED_FOOTER)

    def test_non_bilibili_id_has_no_meta_or_footer(self):
        self.assertFalse(audio_utils.is_bilibili_video_id("dQw4w9WgXcQ"))
        with patch.object(audio_utils, "_bili_open") as mocked:
            self.assertIsNone(audio_utils.get_bilibili_video_meta("dQw4w9WgXcQ"))
        mocked.assert_not_called()
        self.assertEqual(audio_utils.format_bilibili_source_footer(None), "")

    def test_api_failure_is_non_fatal(self):
        with patch.object(audio_utils, "_bili_open", side_effect=OSError("offline")):
            self.assertIsNone(audio_utils.get_bilibili_video_meta("BV1VS1gzUEgx"))
        with patch.object(audio_utils, "_bili_open",
                          return_value=_FakeResponse({"code": -404, "data": None})):
            self.assertIsNone(audio_utils.get_bilibili_video_meta("BV1VS1gzUEgx"))


class TestAppendBiliSourceFooter(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "results.txt"

    def test_prepends_once_and_is_idempotent(self):
        rows = "0:00 Song A - Artist\n0:34 Song B - Artist\n"
        self.path.write_text(rows, encoding="utf-8")
        with patch.object(audio_utils, "_bili_open",
                          return_value=_FakeResponse(VIEW_JSON)) as mocked:
            first = audio_utils.append_bili_source_footer(self.path, "BV1VS1gzUEgx")
            second = audio_utils.append_bili_source_footer(self.path, "BV1VS1gzUEgx")
        self.assertEqual(first, {"ok": True, "added": True, "msg": "added"})
        self.assertEqual(second, {"ok": True, "added": False, "msg": "already present"})
        mocked.assert_called_once()  # no second API call for an existing footer
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(text, EXPECTED_FOOTER + rows)
        self.assertEqual(text.count("Original Bilibili Video:"), 1)

    def test_missing_trailing_newline_keeps_rows(self):
        self.path.write_text("0:00 Song A - Artist", encoding="utf-8")
        with patch.object(audio_utils, "_bili_open",
                          return_value=_FakeResponse(VIEW_JSON)):
            result = audio_utils.append_bili_source_footer(self.path, "BV1VS1gzUEgx")
        self.assertTrue(result["added"])
        self.assertEqual(self.path.read_text(encoding="utf-8"),
                         EXPECTED_FOOTER + "0:00 Song A - Artist\n")

    def test_old_bottom_block_is_migrated_to_top(self):
        old = (
            "0:00 Song A - Artist\n\n"
            "Original Bilibili Video: bilibili.com/video/BV1VS1gzUEgx\n"
            "Original Uploader: 方方_fangfang22\n"
            "Original Date Uploaded: 2026-11-29\n\n"
            f"{TITLE}\n"
        )
        self.path.write_text(old, encoding="utf-8")
        with patch.object(audio_utils, "_bili_open",
                          return_value=_FakeResponse(VIEW_JSON)):
            result = audio_utils.append_bili_source_footer(self.path, "BV1VS1gzUEgx")
        self.assertTrue(result["added"])
        self.assertEqual(self.path.read_text(encoding="utf-8"),
                         EXPECTED_FOOTER + "0:00 Song A - Artist\n")

    def test_failure_leaves_file_untouched(self):
        original = "0:00 Song A - Artist\n"
        self.path.write_text(original, encoding="utf-8")
        with patch.object(audio_utils, "_bili_open", side_effect=OSError("offline")):
            result = audio_utils.append_bili_source_footer(self.path, "BV1VS1gzUEgx")
        self.assertFalse(result["ok"])
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)
        non_bili = audio_utils.append_bili_source_footer(self.path, "dQw4w9WgXcQ")
        self.assertFalse(non_bili["ok"])
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main(verbosity=2)
