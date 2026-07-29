from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


async def retry_async(operation: Callable[[], Awaitable[T]], *, attempts: int, base_seconds: float,
                      logger: logging.Logger, description: str,
                      give_up_exceptions: tuple[type[Exception], ...] = ()) -> T:
    for attempt in range(1, attempts + 1):
        try:
            return await operation()
        except Exception as exc:
            if isinstance(exc, give_up_exceptions):
                logger.error("%s failed permanently: %s", description, exc)
                raise
            if attempt == attempts:
                logger.exception("%s failed after %d attempts", description, attempts)
                raise
            delay = base_seconds * (2 ** (attempt - 1))
            logger.warning("%s failed (attempt %d/%d); retrying in %.1fs", description, attempt, attempts, delay,
                           exc_info=True)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")
