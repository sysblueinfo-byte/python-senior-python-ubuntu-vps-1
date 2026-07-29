from __future__ import annotations

import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import Settings
from facebook import FacebookPublisher
from state import CheckpointStore
from telegram_relay import TelegramRelay


def setup_logging(level: str, log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    console = logging.StreamHandler(sys.stdout)
    disk = RotatingFileHandler(log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    console.setFormatter(formatter)
    disk.setFormatter(formatter)
    logging.basicConfig(level=level, handlers=[console, disk])


async def run() -> None:
    settings = Settings.from_env()
    setup_logging(settings.log_level, settings.log_file)
    logger = logging.getLogger("relay")
    store = CheckpointStore(settings.state_file)
    publisher = FacebookPublisher(settings, logger.getChild("facebook"))
    relay = TelegramRelay(settings, publisher, store, logger.getChild("telegram"))
    try:
        await publisher.start()
        await relay.start()
        await relay.run_forever()
    finally:
        await relay.close()
        await publisher.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        logging.basicConfig(level=logging.ERROR, format="%(levelname)s: %(message)s")
        logging.error("Startup failed: %s", exc)
        raise SystemExit(2) from exc
