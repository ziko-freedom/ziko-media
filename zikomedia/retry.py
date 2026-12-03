"""A small retry-with-backoff helper for calls to the Telegram API.

aiogram raises network/timeout errors as plain exceptions with no built-in retry, and a flaky
connection (not Telegram actually rejecting the request) is common enough on a small VPS that
every caller re-implementing its own backoff loop is error-prone. ``retry_telegram`` centralizes
that one pattern: retry only transient-looking errors, never retry an error Telegram raised to
tell us the request itself is invalid (unauthorized, bad request, forbidden -- those will never
succeed just by trying again).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

logger = logging.getLogger("zikomedia.retry")
T = TypeVar("T")

# Matched by class name (not isinstance checks) so this file does not need to import aiogram's
# exception hierarchy -- these are exactly the aiogram/aiohttp exception class names that
# represent a transient failure (the network, not Telegram's own validation of the request).
_RETRYABLE_NAMES = ("TelegramNetworkError", "TelegramRetryAfter", "ClientConnectorError",
                    "ServerDisconnectedError", "ClientOSError", "TimeoutError", "SocketTimeoutError")


def _is_retryable(exc: BaseException) -> bool:
    # Exact match on the class name (not a substring check): a substring match could be fooled by
    # an unrelated exception class that happens to contain one of these names.
    return type(exc).__name__ in _RETRYABLE_NAMES


async def retry_telegram(
    call: Callable[[], Awaitable[T]], *, attempts: int = 3, base_delay: float = 1.0,
) -> T:
    """Awaits ``call()``, retrying only transient-looking failures with exponential backoff.

    ``call`` is a zero-argument callable (typically a lambda wrapping the real API call) so each
    attempt is a fresh coroutine -- an already-awaited coroutine object cannot be awaited twice.
    Any non-transient exception (TelegramUnauthorizedError, TelegramBadRequest, TelegramForbiddenError,
    ...) propagates immediately on the first attempt, unchanged.
    """
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return await call()
        except Exception as exc:  # noqa: BLE001 - re-raised below if not retryable or attempts exhausted
            if not _is_retryable(exc):
                raise
            last = exc
            if attempt == attempts - 1:
                break
            delay = base_delay * (2 ** attempt)
            logger.warning("Telegram call failed (attempt %d/%d, %s); retrying in %.1fs",
                           attempt + 1, attempts, type(exc).__name__, delay)
            await asyncio.sleep(delay)
    assert last is not None
    raise last
