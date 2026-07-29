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


def _destinations() -> tuple[str, ...]:
    raw = _required("FACEBOOK_DESTINATIONS")
    values = tuple(dict.fromkeys(
        item.strip() for line in raw.splitlines() for item in line.split(",") if item.strip()
    ))
    if not values:
        raise ValueError("FACEBOOK_DESTINATIONS must contain at least one URL")
    if any(not value.startswith(("https://", "http://")) for value in values):
        raise ValueError("FACEBOOK_DESTINATIONS must contain only HTTP(S) URLs")
    return values


def _positive_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _positive_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _boolean(name: str, default: bool) -> bool:
    raw = os.getenv(name, str(default)).strip().lower()
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be one of: true, false, yes, no, 1, 0")


@dataclass(frozen=True, slots=True)
class Settings:
    telegram_api_id: int
    telegram_api_hash: str
    telegram_source_channel: str
    telegram_session: Path
    facebook_storage_state: Path
    facebook_destinations: tuple[str, ...]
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
            facebook_destinations=_destinations(),
            headless=_boolean("HEADLESS", True),
            temp_dir=Path(os.getenv("TEMP_DIR", str(base / "data" / "media"))),
            state_file=Path(os.getenv("STATE_FILE", str(base / "data" / "state.json"))),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            log_file=Path(os.getenv("LOG_FILE", str(base / "logs" / "relay.log"))),
            retry_attempts=_positive_int("RETRY_ATTEMPTS", 4),
            retry_base_seconds=_positive_float("RETRY_BASE_SECONDS", 2.0, minimum=0.1),
            album_settle_seconds=_positive_float("ALBUM_SETTLE_SECONDS", 2.0),
            upload_timeout_seconds=_positive_float("UPLOAD_TIMEOUT_SECONDS", 180.0, minimum=10.0),
            upload_idle_seconds=_positive_float("UPLOAD_IDLE_SECONDS", 4.0, minimum=1.0),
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
