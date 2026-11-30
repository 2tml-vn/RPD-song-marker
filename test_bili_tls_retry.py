"""Regression tests for the Bilibili TLS retry path in audio_utils._bili_open().

The module-level _BILI_SSL_UNVERIFIED flag used to be assigned without a
`global` declaration, so entering the error-retry branch raised
UnboundLocalError instead of retrying (it broke the results.txt metadata
fetch at session completion).

    python -m pytest test_bili_tls_retry.py
"""

import ssl
import unittest
from unittest.mock import patch

import audio_utils


class _FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestBiliOpenTlsRetry(unittest.TestCase):

    def setUp(self):
        self.addCleanup(setattr, audio_utils, "_BILI_SSL_UNVERIFIED",
                        audio_utils._BILI_SSL_UNVERIFIED)
        self.addCleanup(setattr, audio_utils, "_BILI_SSL_CTX",
                        audio_utils._BILI_SSL_CTX)
        audio_utils._BILI_SSL_UNVERIFIED = False
        audio_utils._BILI_SSL_CTX = None

    def test_certificate_error_retries_unverified(self):
        contexts = []

        def fake_urlopen(req, timeout=None, context=None):
            contexts.append(context)
            if len(contexts) == 1:
                raise ssl.SSLError(
                    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
            return _FakeResponse()

        with patch.object(audio_utils.urllib.request, "urlopen",
                          side_effect=fake_urlopen):
            resp = audio_utils._bili_open(
                "https://api.bilibili.com/x/web-interface/view?bvid=BV1VS1gzUEgx")

        self.assertIsInstance(resp, _FakeResponse)
        self.assertEqual(len(contexts), 2, "certificate failure must retry once")
        self.assertTrue(audio_utils._BILI_SSL_UNVERIFIED)
        self.assertEqual(contexts[1].verify_mode, ssl.CERT_NONE)

    def test_non_certificate_error_reraised(self):
        with patch.object(audio_utils.urllib.request, "urlopen",
                          side_effect=ssl.SSLError("connection reset")):
            with self.assertRaises(ssl.SSLError):
                audio_utils._bili_open("https://api.bilibili.com/x/test")
        self.assertFalse(audio_utils._BILI_SSL_UNVERIFIED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
