"""Shazam client construction and calls with a bounded retry ladder.

ShazamIO ships an HTTP client with ``ExponentialRetry(attempts=20,
max_timeout=60)``. A single HTTP 429 therefore becomes roughly 12 minutes of
silent ``asyncio.sleep`` per call — far too long for the interactive marker
workflow, and long enough to keep hammering an endpoint that already said
"stop". This module therefore builds clients with a short retry ladder. It
imposes no total time budget on calls: a slow-but-answering server is allowed
to finish, and a stalled socket is bounded only by aiohttp's own per-request
timeout defaults.

A 429 is surfaced as :class:`ShazamRateLimitedError`; the recognize caller
waits and retries the same window, while other callers may degrade gracefully.
"""
import logging
import time

from aiohttp_retry import ExponentialRetry
from shazamio import Shazam
from shazamio.exceptions import RateLimited

from config import SHAZAM_CONFIG

logger = logging.getLogger("JRPD")


class ShazamRateLimitedError(Exception):
    """Shazam answered HTTP 429. Do not retry into the throttle."""


def create_shazam_client(language: str = "ja-JP", endpoint_country: str = "JP") -> Shazam:
    """Build a Shazam client with a bounded retry ladder."""
    retries = ExponentialRetry(
        attempts=max(1, int(SHAZAM_CONFIG.get('retry_attempts', 3))),
        start_timeout=0.1,
        max_timeout=float(SHAZAM_CONFIG.get('retry_max_wait', 2.0)),
        statuses={429, 500, 502, 503, 504},
    )
    # Keep Shazam's own HTTP client (it owns and closes the aiohttp session).
    # Swapping its retry policy before the first request is enough: HTTPClient
    # builds its RetryClient lazily, on the first call.
    client = Shazam(language=language, endpoint_country=endpoint_country)
    client.http_client.retry_options = retries
    return client


async def call_shazam(label: str, coro):
    """Await one ShazamIO coroutine with visible logging.

    ``RateLimited`` is converted to ``ShazamRateLimitedError`` so callers can
    distinguish "the server throttled us" from an ordinary no-match/error.
    There is deliberately no JRPD-level time budget here: calls run until
    ShazamIO/aiohttp answer or fail on their own timeouts.
    """
    started = time.monotonic()
    logger.debug(" [Shazam] %s: request started", label)
    try:
        try:
            return await coro
        except RateLimited as exc:
            logger.warning(
                " [Shazam] %s: rate-limited (HTTP 429) after %.1fs",
                label, time.monotonic() - started,
            )
            raise ShazamRateLimitedError(str(exc)) from exc
    finally:
        logger.debug(" [Shazam] %s: call ended in %.1fs", label, time.monotonic() - started)
