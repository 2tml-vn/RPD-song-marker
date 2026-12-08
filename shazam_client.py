"""Bounded Shazam client construction and calls.

ShazamIO ships an HTTP client with ``ExponentialRetry(attempts=20,
max_timeout=60)``. A single HTTP 429 therefore becomes roughly 12 minutes of
silent ``asyncio.sleep`` per call — far too long for the interactive marker
workflow, and long enough to keep hammering an endpoint that already said
"stop". This module builds clients with a short retry ladder and wraps every
call with a total time budget so a stalled socket cannot hang the session.

A 429 is surfaced as :class:`ShazamRateLimitedError`; callers should treat it
as "skip Shazam for this pass and let the next engine answer".
"""
import asyncio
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
    """Await one ShazamIO coroutine with a hard timeout and visible logging.

    ``RateLimited`` is converted to ``ShazamRateLimitedError`` so callers can
    distinguish "the server throttled us" from an ordinary no-match/error.
    Timeouts propagate as ``asyncio.TimeoutError`` for the normal error path.
    """
    budget = float(SHAZAM_CONFIG.get('timeout', 15.0) or 15.0)
    started = time.monotonic()
    logger.debug(" [Shazam] %s: request started (budget %.1fs)", label, budget)
    try:
        try:
            return await asyncio.wait_for(coro, timeout=budget)
        except RateLimited as exc:
            logger.warning(
                " [Shazam] %s: rate-limited (HTTP 429) after %.1fs — stop asking Shazam",
                label, time.monotonic() - started,
            )
            raise ShazamRateLimitedError(str(exc)) from exc
        except asyncio.TimeoutError:
            logger.warning(" [Shazam] %s: timed out after %.1fs", label, budget)
            raise
    finally:
        logger.debug(" [Shazam] %s: call ended in %.1fs", label, time.monotonic() - started)
