import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from state import CheckpointStore
from telegram_relay import TelegramRelay


class PublisherThatFailsPage:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def publish_destination(self, destination: str, text: str, media: list[Path]) -> None:
        self.calls.append(destination)
        if destination == "page":
            raise RuntimeError("page unavailable")


@pytest.mark.asyncio
async def test_group_runs_when_page_fails_and_temp_is_cleaned(tmp_path: Path) -> None:
    # Construct only the method dependencies; no Telegram network/client is used.
    relay = TelegramRelay.__new__(TelegramRelay)
    relay.settings = SimpleNamespace(
        temp_dir=tmp_path / "media", retry_attempts=1, retry_base_seconds=0.001,
    )
    relay.publisher = PublisherThatFailsPage()
    relay.store = CheckpointStore(tmp_path / "state.json")
    relay.logger = logging.getLogger("test.relay")
    message = SimpleNamespace(id=42, message="مرحبا", media=None)

    await relay._relay_locked([message])

    assert relay.publisher.calls == ["page", "group"]
    assert relay.store.pending_destinations([42], ("page", "group")) == ("page",)
    assert not list(relay.settings.temp_dir.glob("*"))
