import logging

import pytest

from retry import retry_async


@pytest.mark.asyncio
async def test_retry_eventually_returns() -> None:
    calls = 0
    async def operation() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise OSError("temporary")
        return "ok"
    assert await retry_async(operation, attempts=3, base_seconds=0.001, logger=logging.getLogger("test"), description="test") == "ok"
    assert calls == 3
