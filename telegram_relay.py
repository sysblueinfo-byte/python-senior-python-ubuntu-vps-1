from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from pathlib import Path

from telethon import TelegramClient, events
from telethon.tl.custom.message import Message

from config import Settings
from facebook import FacebookPublisher, FacebookPublishUncertainError, FacebookSessionExpiredError
from retry import retry_async
from state import CheckpointStore


class TelegramRelay:
    def __init__(self, settings: Settings, publisher: FacebookPublisher, store: CheckpointStore, logger: logging.Logger) -> None:
        self.settings, self.publisher, self.store, self.logger = settings, publisher, store, logger
        self.client = TelegramClient(str(settings.telegram_session), settings.telegram_api_id, settings.telegram_api_hash)
        self._source = None
        self._active_albums: set[int] = set()
        self._relay_lock = asyncio.Lock()
        self._fatal_error: FacebookSessionExpiredError | None = None

    async def start(self) -> None:
        await self.client.start()
        if os.name == "posix" and self.settings.telegram_session.exists():
            self.settings.telegram_session.chmod(0o600)
        self._source = await self.client.get_entity(self.settings.telegram_source_channel)
        if not self.store.initialized:
            latest = await self.client.get_messages(self._source, limit=1)
            latest_message = latest[0] if latest else None
            self.store.mark_baseline(latest_message.id if latest_message else 0)
        self.client.add_event_handler(self._on_message, events.NewMessage(chats=self._source))
        self.client.add_event_handler(self._on_album, events.Album(chats=self._source))
        await self._recover_incomplete_messages()
        self.logger.info("Listening to Telegram channel %s", self.settings.telegram_source_channel)

    async def run_forever(self) -> None:
        while True:
            try:
                if not self.client.is_connected():
                    await self.client.connect()
                await self.client.run_until_disconnected()
                if self._fatal_error:
                    raise self._fatal_error
                if not self.client.is_connected():
                    self.logger.warning("Telegram disconnected; reconnecting")
                    await asyncio.sleep(self.settings.retry_base_seconds)
            except asyncio.CancelledError:
                raise
            except FacebookSessionExpiredError:
                self.logger.critical("Facebook session expired; relay stopped until storage_state.json is refreshed")
                raise
            except Exception:
                self.logger.exception("Telegram connection lost; reconnecting")
                await asyncio.sleep(self.settings.retry_base_seconds)

    async def close(self) -> None:
        await self.client.disconnect()

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        message = event.message
        # Persist receipt before any album-settle delay or relay-lock wait. A
        # later Telegram ID can therefore never hide this message behind the
        # checkpoint high-water mark.
        self.store.mark_pending([message.id])
        if message.grouped_id:
            return  # events.Album emits the complete, ordered group.
        await self._relay([message])

    async def _on_album(self, event: events.Album.Event) -> None:
        messages = sorted(event.messages, key=lambda message: message.id)
        self.store.mark_pending([message.id for message in messages])
        group_id = messages[0].grouped_id if messages else None
        if group_id and group_id in self._active_albums:
            return
        if group_id:
            self._active_albums.add(group_id)
        try:
            if self.settings.album_settle_seconds:
                await asyncio.sleep(self.settings.album_settle_seconds)
            await self._relay(messages)
        finally:
            if group_id:
                self._active_albums.discard(group_id)

    async def _recover_incomplete_messages(self) -> None:
        """Replay durable pending IDs and messages received while offline."""
        pending_ids = self.store.pending_message_ids(self.settings.facebook_destinations)
        recovered: dict[int, Message] = {}
        if pending_ids:
            pending_messages = await self.client.get_messages(self._source, ids=list(pending_ids))
            if not isinstance(pending_messages, list):
                pending_messages = [pending_messages]
            for message in pending_messages:
                if message is not None:
                    recovered[message.id] = message
            missing = sorted(set(pending_ids) - set(recovered))
            if missing:
                self.logger.critical(
                    "Pending Telegram message(s) no longer exist and cannot be recovered: %s",
                    missing,
                )

        async for message in self.client.iter_messages(
            self._source,
            min_id=self.store.last_message_id,
            reverse=True,
        ):
            recovered[message.id] = message

        grouped: dict[int, list[Message]] = {}
        batches: list[list[Message]] = []
        for message in sorted(recovered.values(), key=lambda item: item.id):
            if message.grouped_id:
                grouped.setdefault(int(message.grouped_id), []).append(message)
            else:
                batches.append([message])
        batches.extend(sorted(
            (sorted(messages, key=lambda item: item.id) for messages in grouped.values()),
            key=lambda messages: messages[0].id,
        ))
        batches.sort(key=lambda messages: messages[0].id)

        if batches:
            self.logger.warning(
                "Recovering %d Telegram batch(es) from checkpoint/channel history",
                len(batches),
            )
        for messages in batches:
            self.store.mark_pending([message.id for message in messages])
            await self._relay(messages)

    async def _relay(self, messages: list[Message]) -> None:
        async with self._relay_lock:
            await self._relay_locked(messages)

    async def _relay_locked(self, messages: list[Message]) -> None:
        ids = [message.id for message in messages]
        if not ids:
            self.logger.warning("Ignoring an empty Telegram event")
            return
        if all(self.store.is_complete(message_id, self.settings.facebook_destinations) for message_id in ids):
            self.logger.info("Skipping already published Telegram message(s): %s", ids)
            return
        self.store.mark_pending(ids)
        text = next((message.message for message in messages if message.message), "")
        directory = self.settings.temp_dir / str(uuid.uuid4())
        started = time.monotonic()
        try:
            media = await self._download_media(messages, directory)
            media_details = ", ".join(f"{path.suffix.lower() or 'unknown'}:{path.stat().st_size}" for path in media) or "none"
            self.logger.info("Telegram ids=%s media=%s", ids, media_details)
            pending = self.store.pending_destinations(ids, self.settings.facebook_destinations)
            for destination in pending:
                previous_attempt = self.store.destination_attempt(ids, destination)
                if previous_attempt is not None:
                    evidence = await self.publisher.reconcile_destination(
                        destination,
                        text,
                        media,
                        baseline=set(previous_attempt["baseline"]),
                        started_at=float(previous_attempt["started_at"]),
                    )
                    if evidence is None:
                        self.logger.critical(
                            "Facebook destination=%s remains ambiguous; refusing an automatic retry "
                            "to prevent a duplicate telegram_ids=%s",
                            destination,
                            ids,
                        )
                        continue
                    self.store.mark_destination_published(ids, destination)
                    self.logger.info(
                        "Facebook destination=%s recovered permalink=%s post_id=%s telegram_ids=%s",
                        destination,
                        evidence.permalink,
                        evidence.post_id,
                        ids,
                    )
                    continue
                try:
                    evidence = await retry_async(
                        lambda destination=destination: self.publisher.publish_destination(
                            destination,
                            text,
                            media,
                            before_publish=lambda baseline, destination=destination: (
                                self.store.mark_destination_attempted(ids, destination, baseline)
                            ),
                        ),
                        attempts=self.settings.retry_attempts,
                        base_seconds=self.settings.retry_base_seconds,
                        logger=self.logger,
                        description=f"Facebook destination={destination}; telegram_ids={ids}",
                        give_up_exceptions=(FacebookSessionExpiredError, FacebookPublishUncertainError),
                    )
                    self.store.mark_destination_published(ids, destination)
                    self.logger.info(
                        "Facebook destination=%s result=success permalink=%s post_id=%s telegram_ids=%s",
                        destination,
                        getattr(evidence, "permalink", "unavailable"),
                        getattr(evidence, "post_id", "unavailable"),
                        ids,
                    )
                except FacebookSessionExpiredError as exc:
                    self._fatal_error = exc
                    self.logger.critical("Facebook session expired; stopping relay: %s", exc)
                    await self.client.disconnect()
                    return
                except FacebookPublishUncertainError as exc:
                    self.logger.critical(
                        "Facebook destination=%s result=ambiguous telegram_ids=%s reason=%s; "
                        "checkpoint not advanced and automatic retry disabled",
                        destination,
                        ids,
                        exc,
                    )
                except Exception as exc:
                    # A Page failure must never prevent the independent Group
                    # attempt. Its absent delivery checkpoint causes a safe retry.
                    self.logger.error("Facebook destination=%s result=failed telegram_ids=%s reason=%s", destination, ids, exc)
            if not self.store.pending_destinations(ids, self.settings.facebook_destinations):
                self.store.mark_complete(ids)
                self.logger.info("Relay completed telegram_ids=%s elapsed=%.2fs", ids, time.monotonic() - started)
            else:
                self.logger.warning("Relay incomplete telegram_ids=%s elapsed=%.2fs", ids, time.monotonic() - started)
        except Exception:
            self.logger.exception("Relay failed for Telegram message(s): %s; checkpoint was not advanced", ids)
        finally:
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError:
                self.logger.warning("Could not remove temporary media directory %s", directory, exc_info=True)

    async def _download_media(self, messages: list[Message], directory: Path) -> list[Path]:
        directory.mkdir(parents=True, exist_ok=True)
        downloaded: list[Path] = []
        for message in messages:
            if not message.media:
                continue
            timeout = float(getattr(self.settings, "upload_timeout_seconds", 180.0))
            try:
                async with asyncio.timeout(timeout):
                    target = await message.download_media(file=str(directory))
            except TimeoutError as exc:
                raise TimeoutError(
                    f"Telegram media download timed out after {timeout:.0f}s for message {message.id}"
                ) from exc
            if target:
                downloaded.append(Path(target))
        return downloaded
