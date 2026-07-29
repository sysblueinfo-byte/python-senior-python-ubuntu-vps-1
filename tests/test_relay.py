import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from facebook import FacebookPublishUncertainError, PublishEvidence
from state import CheckpointStore
from telegram_relay import TelegramRelay


class PublisherThatFailsPage:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def publish_destination(
        self,
        destination: str,
        text: str,
        media: list[Path],
        *,
        before_publish=None,
    ) -> PublishEvidence:
        self.calls.append(destination)
        if destination.endswith("/page"):
            raise RuntimeError("page unavailable")
        if before_publish:
            before_publish(set())
        return PublishEvidence("https://facebook.example/posts/1", "1", True)


@pytest.mark.asyncio
async def test_group_runs_when_page_fails_and_temp_is_cleaned(tmp_path: Path) -> None:
    # Construct only the method dependencies; no Telegram network/client is used.
    relay = TelegramRelay.__new__(TelegramRelay)
    relay.settings = SimpleNamespace(
        temp_dir=tmp_path / "media", retry_attempts=1, retry_base_seconds=0.001,
        facebook_destinations=("https://facebook.example/page", "https://facebook.example/group"),
        upload_timeout_seconds=1,
    )
    relay.publisher = PublisherThatFailsPage()
    relay.store = CheckpointStore(tmp_path / "state.json")
    relay.logger = logging.getLogger("test.relay")
    message = SimpleNamespace(id=42, message="مرحبا", media=None)

    await relay._relay_locked([message])

    assert relay.publisher.calls == ["https://facebook.example/page", "https://facebook.example/group"]
    assert relay.store.pending_destinations([42], relay.settings.facebook_destinations) == ("https://facebook.example/page",)
    assert not list(relay.settings.temp_dir.glob("*"))


class RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[str] = []
        self.reconciled: list[str] = []

    async def publish_destination(
        self,
        destination: str,
        text: str,
        media: list[Path],
        *,
        before_publish=None,
    ) -> PublishEvidence:
        self.published.append(text)
        if before_publish:
            before_publish(set())
        post_id = str(len(self.published))
        return PublishEvidence(f"https://facebook.example/posts/{post_id}", post_id, True)

    async def reconcile_destination(self, destination, text, media, *, baseline, started_at):
        self.reconciled.append(text)
        return PublishEvidence("https://facebook.example/posts/20", "20", True)


class FakeTelegramClient:
    def __init__(self, pending, missed) -> None:
        self.pending = {message.id: message for message in pending}
        self.missed = missed

    async def get_messages(self, source, *, ids=None, limit=None):
        if ids is not None:
            return [self.pending.get(message_id) for message_id in ids]
        return self.missed[-1:] if limit else []

    async def iter_messages(self, source, *, min_id, reverse):
        assert reverse is True
        for message in self.missed:
            if message.id > min_id:
                yield message


def _relay_for_test(tmp_path: Path, publisher) -> TelegramRelay:
    relay = TelegramRelay.__new__(TelegramRelay)
    relay.settings = SimpleNamespace(
        temp_dir=tmp_path / "media",
        retry_attempts=3,
        retry_base_seconds=0.001,
        facebook_destinations=("https://facebook.example/page",),
        upload_timeout_seconds=0.05,
    )
    relay.publisher = publisher
    relay.store = CheckpointStore(tmp_path / "state.json")
    relay.logger = logging.getLogger("test.relay")
    relay._relay_lock = __import__("asyncio").Lock()
    relay._source = object()
    return relay


@pytest.mark.asyncio
async def test_restart_recovers_pending_missed_and_album_in_id_order(tmp_path: Path) -> None:
    publisher = RecordingPublisher()
    relay = _relay_for_test(tmp_path, publisher)
    relay.store.mark_pending([10])
    relay.store.mark_complete([11])
    pending = SimpleNamespace(id=10, grouped_id=None, message="pending-10", media=None)
    missed = [
        SimpleNamespace(id=12, grouped_id=None, message="missed-12", media=None),
        SimpleNamespace(id=14, grouped_id=500, message="", media=None),
        SimpleNamespace(id=13, grouped_id=500, message="album-13", media=None),
    ]
    relay.client = FakeTelegramClient([pending], missed)

    await relay._recover_incomplete_messages()

    assert publisher.published == ["pending-10", "missed-12", "album-13"]
    assert relay.store.last_message_id == 14
    assert relay.store.pending_message_ids(relay.settings.facebook_destinations) == ()


@pytest.mark.asyncio
async def test_ambiguous_attempt_is_reconciled_without_duplicate_click(tmp_path: Path) -> None:
    publisher = RecordingPublisher()
    relay = _relay_for_test(tmp_path, publisher)
    relay.store.mark_pending([20])
    relay.store.mark_destination_attempted(
        [20],
        relay.settings.facebook_destinations[0],
        {"https://facebook.example/posts/old"},
    )
    message = SimpleNamespace(id=20, grouped_id=None, message="recover-me", media=None)

    await relay._relay_locked([message])

    assert publisher.published == []
    assert publisher.reconciled == ["recover-me"]
    assert relay.store.is_complete(20, relay.settings.facebook_destinations)


@pytest.mark.asyncio
async def test_ambiguous_publish_is_not_retried_or_checkpointed(tmp_path: Path) -> None:
    class UncertainPublisher(RecordingPublisher):
        async def publish_destination(self, destination, text, media, *, before_publish=None):
            self.published.append(text)
            if before_publish:
                before_publish(set())
            raise FacebookPublishUncertainError("verification timed out after click")

    publisher = UncertainPublisher()
    relay = _relay_for_test(tmp_path, publisher)
    message = SimpleNamespace(id=30, grouped_id=None, message="one-click", media=None)

    await relay._relay_locked([message])

    assert publisher.published == ["one-click"]
    assert not relay.store.is_complete(30, relay.settings.facebook_destinations)
    assert relay.store.destination_attempt([30], relay.settings.facebook_destinations[0])


@pytest.mark.asyncio
async def test_media_download_has_a_hard_timeout(tmp_path: Path) -> None:
    import asyncio

    class StalledMessage:
        id = 40
        media = object()

        async def download_media(self, *, file):
            await asyncio.Event().wait()

    relay = _relay_for_test(tmp_path, RecordingPublisher())
    directory = tmp_path / "download"

    with pytest.raises(TimeoutError, match="message 40"):
        await relay._download_media([StalledMessage()], directory)
