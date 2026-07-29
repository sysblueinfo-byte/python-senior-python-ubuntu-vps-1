from __future__ import annotations

import asyncio
import logging
import shutil
import time
import uuid
from pathlib import Path

from telethon import TelegramClient, events
from telethon.tl.custom.message import Message

from config import Settings
from facebook import FacebookPublisher
from retry import retry_async
from state import CheckpointStore


class TelegramRelay:
    def __init__(self, settings: Settings, publisher: FacebookPublisher, store: CheckpointStore, logger: logging.Logger) -> None:
        self.settings, self.publisher, self.store, self.logger = settings, publisher, store, logger
        self.client = TelegramClient(str(settings.telegram_session), settings.telegram_api_id, settings.telegram_api_hash)
        self._source = None
        self._active_albums: set[int] = set()
        self._relay_lock = asyncio.Lock()

    async def start(self) -> None:
        await self.client.start()
        self._source = await self.client.get_entity(self.settings.telegram_source_channel)
        self.client.add_event_handler(self._on_message, events.NewMessage(chats=self._source))
        self.client.add_event_handler(self._on_album, events.Album(chats=self._source))
        self.logger.info("Listening to Telegram channel %s", self.settings.telegram_source_channel)

    async def run_forever(self) -> None:
        while True:
            try:
                if not self.client.is_connected():
                    await self.client.connect()
                await self.client.run_until_disconnected()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("Telegram connection lost; reconnecting")
                await asyncio.sleep(self.settings.retry_base_seconds)

    async def close(self) -> None:
        await self.client.disconnect()

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        message = event.message
        if message.grouped_id:
            return  # events.Album emits the complete, ordered group.
        await self._relay([message])

    async def _on_album(self, event: events.Album.Event) -> None:
        messages = list(event.messages)
        group_id = messages[0].grouped_id if messages else None
        if group_id and group_id in self._active_albums:
            return
        if group_id:
            self._active_albums.add(group_id)
        try:
            await self._relay(messages)
        finally:
            if group_id:
                self._active_albums.discard(group_id)

    async def _relay(self, messages: list[Message]) -> None:
        async with self._relay_lock:
            await self._relay_locked(messages)

    async def _relay_locked(self, messages: list[Message]) -> None:
        ids = [message.id for message in messages]
        if all(self.store.contains(message_id) for message_id in ids):
            self.logger.info("Skipping already published Telegram message(s): %s", ids)
            return
        text = next((message.message for message in messages if message.message), "")
        directory = self.settings.temp_dir / str(uuid.uuid4())
        started = time.monotonic()
        try:
            media = await self._download_media(messages, directory)
            media_details = ", ".join(f"{path.suffix.lower() or 'unknown'}:{path.stat().st_size}" for path in media) or "none"
            self.logger.info("Telegram ids=%s media=%s", ids, media_details)
            pending = self.store.pending_destinations(ids, ("page", "group"))
            for destination in pending:
                try:
                    await retry_async(
                        lambda destination=destination: self.publisher.publish_destination(destination, text, media),
                        attempts=self.settings.retry_attempts,
                        base_seconds=self.settings.retry_base_seconds,
                        logger=self.logger,
                        description=f"Facebook {destination}; telegram_ids={ids}",
                    )
                    self.store.mark_destination_published(ids, destination)
                    self.logger.info("Facebook %s result=success telegram_ids=%s", destination, ids)
                except Exception as exc:
                    # A Page failure must never prevent the independent Group
                    # attempt. Its absent delivery checkpoint causes a safe retry.
                    self.logger.error("Facebook %s result=failed telegram_ids=%s reason=%s", destination, ids, exc)
            if not self.store.pending_destinations(ids, ("page", "group")):
                self.store.mark_complete(ids)
                self.logger.info("Relay completed telegram_ids=%s elapsed=%.2fs", ids, time.monotonic() - started)
            else:
                self.logger.warning("Relay incomplete telegram_ids=%s elapsed=%.2fs", ids, time.monotonic() - started)
        except Exception:
            self.logger.exception("Relay failed for Telegram message(s): %s; checkpoint was not advanced", ids)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def _download_media(self, messages: list[Message], directory: Path) -> list[Path]:
        directory.mkdir(parents=True, exist_ok=True)
        downloaded: list[Path] = []
        for message in messages:
            if not message.media:
                continue
            target = await message.download_media(file=str(directory))
            if target:
                downloaded.append(Path(target))
        return downloaded
