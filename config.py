"""Configuration validation for the Telegram to Facebook relay."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _selectors(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.getenv(name, "").strip()
    return tuple(item.strip() for item in raw.split(",") if item.strip()) if raw else default


@dataclass(frozen=True, slots=True)
class Settings:
    telegram_api_id: int
    telegram_api_hash: str
    telegram_source_channel: str
    telegram_session: Path
    facebook_storage_state: Path
    facebook_page_url: str
    facebook_group_url: str
    headless: bool
    temp_dir: Path
    state_file: Path
    log_level: str
    log_file: Path
    retry_attempts: int
    retry_base_seconds: float
    album_settle_seconds: float
    upload_timeout_seconds: float
    upload_idle_seconds: float
    composer_selectors: tuple[str, ...]
    open_composer_selectors: tuple[str, ...]
    publish_selectors: tuple[str, ...]

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        try:
            api_id = int(_required("TELEGRAM_API_ID"))
        except ValueError as exc:
            raise ValueError("TELEGRAM_API_ID must be an integer") from exc
        base = Path.cwd()
        return cls(
            telegram_api_id=api_id,
            telegram_api_hash=_required("TELEGRAM_API_HASH"),
            telegram_source_channel=_required("TELEGRAM_SOURCE_CHANNEL"),
            telegram_session=Path(os.getenv("TELEGRAM_SESSION", "telegram.session")),
            facebook_storage_state=Path(_required("FACEBOOK_STORAGE_STATE")),
            facebook_page_url=_required("FACEBOOK_PAGE_URL"),
            facebook_group_url=_required("FACEBOOK_GROUP_URL"),
            headless=os.getenv("HEADLESS", "true").lower() in {"1", "true", "yes"},
            temp_dir=Path(os.getenv("TEMP_DIR", str(base / "data" / "media"))),
            state_file=Path(os.getenv("STATE_FILE", str(base / "data" / "state.json"))),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            log_file=Path(os.getenv("LOG_FILE", str(base / "logs" / "relay.log"))),
            retry_attempts=max(1, int(os.getenv("RETRY_ATTEMPTS", "4"))),
            retry_base_seconds=max(0.1, float(os.getenv("RETRY_BASE_SECONDS", "2"))),
            album_settle_seconds=max(0.0, float(os.getenv("ALBUM_SETTLE_SECONDS", "2"))),
            upload_timeout_seconds=max(10.0, float(os.getenv("UPLOAD_TIMEOUT_SECONDS", "180"))),
            upload_idle_seconds=max(1.0, float(os.getenv("UPLOAD_IDLE_SECONDS", "4"))),
            composer_selectors=_selectors("FACEBOOK_COMPOSER_SELECTORS", (
                'div[contenteditable="true"][role="textbox"]', 'div[role="textbox"][contenteditable="true"]',
                'div[contenteditable="true"]', 'textarea[name="xhpc_message"]', 'textarea',
            )),
            open_composer_selectors=_selectors("FACEBOOK_OPEN_COMPOSER_SELECTORS", (
                'div[role="button"]:has-text("What\'s on your mind?")',
                'div[role="button"]:has-text("بم تفكر؟")',
                'div[role="button"]:has-text("Create post")',
                'div[role="button"]:has-text("إنشاء منشور")',
                '[aria-label="Create post"]', '[aria-label="إنشاء منشور"]',
            )),
            publish_selectors=_selectors("FACEBOOK_PUBLISH_SELECTORS", (
                'div[aria-label="Post"]', 'button[aria-label="Post"]', 'div[role="button"][aria-label="Post"]',
                'button:has-text("Post")', 'div[role="button"]:has-text("Post")',
                'div[aria-label="نشر"]', 'button[aria-label="نشر"]', 'div[role="button"]:has-text("نشر")',
            )),
        )
